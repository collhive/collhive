/**
 * Sociable tests for useChatEngine.hydrateTurns — history images mapping.
 *
 * Verifies that when a MessageOut has images:[{data, media_type}] on the
 * assistant entry, the hydrated turn carries toolImages with the matching
 * data/media_type, covering the persist→read→hydrate path.
 *
 * Uses the same harness as useChatEngine.toolImage.test.tsx (real hook,
 * real PlatformAdapter, FakeWebSocket, faked fetch).  hydrateTurns is called
 * directly on result.current because it is part of the hook's return value.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { useChatEngine } from "./useChatEngine";

// ---------------------------------------------------------------------------
// Fake WebSocket (identical to useChatEngine.toolImage.test.tsx)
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
}

// ---------------------------------------------------------------------------
// Minimal adapter / fetch fakes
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

function wrapper(adapter: PlatformAdapter) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  };
}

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

  return { result };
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

describe("useChatEngine.hydrateTurns — history images", () => {
  it("assistant message with one image → turn has toolImages with matching data and media_type", async () => {
    const { result } = await bootHook(makeAdapter());

    const b64 = "iVBORw0KGgo="; // arbitrary base64

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "hello",
          created_at: "2025-01-01T00:00:00Z",
          images: [],
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "here is the image",
          created_at: "2025-01-01T00:00:01Z",
          images: [{ data: b64, media_type: "image/png" }],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));

    const turn = result.current.turns[0];
    expect(turn.toolImages).toHaveLength(1);
    expect(turn.toolImages?.[0].data).toBe(b64);
    expect(turn.toolImages?.[0].media_type).toBe("image/png");
  });

  it("assistant message with no images → toolImages is undefined or empty", async () => {
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "hello",
          created_at: "2025-01-01T00:00:00Z",
          images: [],
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "text only",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));

    const images = result.current.turns[0].toolImages;
    expect(images == null || images.length === 0).toBe(true);
  });

  it("multiple images on one assistant message → all in toolImages", async () => {
    const { result } = await bootHook(makeAdapter());

    const imgs = [
      { data: "Zmlyc3Q=", media_type: "image/png" },
      { data: "c2Vjb25k", media_type: "image/webp" },
    ];

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "two views",
          created_at: "2025-01-01T00:00:00Z",
          images: [],
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "two images",
          created_at: "2025-01-01T00:00:01Z",
          images: imgs,
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));

    const toolImages = result.current.turns[0].toolImages ?? [];
    expect(toolImages).toHaveLength(2);
    expect(toolImages[0]).toMatchObject({ data: "Zmlyc3Q=", media_type: "image/png" });
    expect(toolImages[1]).toMatchObject({ data: "c2Vjb25k", media_type: "image/webp" });
  });
});
