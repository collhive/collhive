/**
 * Sociable reconnect / backoff tests for useChatEngine.
 *
 * Real hook + real connectChat + real onClose/onOpen handlers.
 * Only the true external seams are faked:
 *   1. WebSocket transport (FakeWebSocket — controllable close/open)
 *   2. fetch (init() HTTP calls — getTenantConfig / getMe)
 *   3. setTimeout / clearTimeout (vi.useFakeTimers() — so we can advance time precisely)
 *
 * Fake-timer sequencing note:
 *   vi.useFakeTimers() is activated AFTER bootHook() completes, because waitFor()
 *   internally uses setInterval and would deadlock under captured fake timers.
 *   After the WS is open we switch to fake timers; vi.useRealTimers() restores them
 *   in afterEach.
 *
 * shouldReconnect semantics (read directly from useChatEngine.ts):
 *   Recoverable codes (reconnect): 1001, 1006, 1011
 *   Non-recoverable (no reconnect): everything else
 *     1000 → "other"
 *     4001 → "auth"
 *     1003 → "version"
 *
 * RECONNECT_DELAYS_MS = [1000, 2000, 4000, 8000, 16000]
 *   Attempt 0 → delay 1000ms
 *   Attempt 1 → delay 2000ms
 *   Attempt 2 → delay 4000ms
 *   Attempt 3 → delay 8000ms
 *   Attempt 4 → delay 16000ms
 *   Attempt 5 (= length) → exhausted, wsStatus="closed"
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { useChatEngine } from "./useChatEngine";

// ---------------------------------------------------------------------------
// FakeWebSocket — tracks ALL instances so reconnect tests can find each one
// ---------------------------------------------------------------------------

class FakeWebSocket {
  /** Every instance ever created — cleared in beforeEach. */
  static instances: FakeWebSocket[] = [];

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  readonly url: string;
  readonly sentFrames: unknown[] = [];
  closed = false;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }

  send(data: string) {
    try {
      this.sentFrames.push(JSON.parse(data));
    } catch {
      this.sentFrames.push(data);
    }
  }

  close() {
    this.closed = true;
  }

  // ---- helpers called by tests ----

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }

  triggerClose(code = 1000) {
    const event = new CloseEvent("close", { code, wasClean: code === 1000 });
    this.onclose?.(event);
  }
}

// ---------------------------------------------------------------------------
// Minimal real adapter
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
// Fake fetch for init()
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
          JSON.stringify({ id: "u1", email: "u@example.com", display_name: "U", role: "user" }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      );
    }
    return Promise.resolve(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  });
}

// ---------------------------------------------------------------------------
// Wrapper
// ---------------------------------------------------------------------------

function wrapper(adapter: PlatformAdapter) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <PlatformAdapterProvider adapter={adapter}>{children}</PlatformAdapterProvider>;
  };
}

// ---------------------------------------------------------------------------
// bootHook: runs with REAL timers so waitFor() works.
// Returns after the first WS is open and wsStatus === "open".
// Caller switches to fake timers afterwards.
// ---------------------------------------------------------------------------

async function bootHook(adapter: PlatformAdapter) {
  const onSignOut = vi.fn();
  const { result, unmount } = renderHook(() => useChatEngine(onSignOut), {
    wrapper: wrapper(adapter),
  });

  // Wait for init() to construct the WS (real timers — waitFor works)
  await waitFor(() => expect(FakeWebSocket.instances.length).toBeGreaterThan(0));

  // Simulate server accepting the first socket
  await act(async () => {
    FakeWebSocket.instances[0].triggerOpen();
  });

  await waitFor(() => expect(result.current.wsStatus).toBe("open"));

  return { result, onSignOut, unmount };
}

// ---------------------------------------------------------------------------
// Setup / teardown
// ---------------------------------------------------------------------------

let originalWebSocket: typeof WebSocket;
let originalFetch: typeof fetch;

beforeEach(() => {
  originalWebSocket = globalThis.WebSocket;
  originalFetch = globalThis.fetch;
  // biome-ignore lint/suspicious/noExplicitAny: replacing global for tests
  (globalThis as any).WebSocket = FakeWebSocket;
  FakeWebSocket.instances = [];
  globalThis.fetch = makeFakeFetch();
  // NOTE: do NOT call vi.useFakeTimers() here — bootHook() needs real timers.
  // Each test activates fake timers after bootHook() returns.
});

afterEach(() => {
  // Restore real timers (no-op if fake timers were never activated).
  vi.useRealTimers();
  globalThis.WebSocket = originalWebSocket;
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe("useChatEngine — WebSocket reconnect / backoff", () => {
  it("schedules a reconnect after 1000ms on a recoverable close (code 1006)", async () => {
    const adapter = makeAdapter();
    const { result } = await bootHook(adapter);
    expect(FakeWebSocket.instances).toHaveLength(1);

    vi.useFakeTimers();
    try {
      // Trigger a recoverable close
      await act(async () => {
        FakeWebSocket.instances[0].triggerClose(1006);
      });

      // wsStatus goes back to "connecting" — reconnect is scheduled
      expect(result.current.wsStatus).toBe("connecting");

      // No second WS yet — timer hasn't fired
      expect(FakeWebSocket.instances).toHaveLength(1);

      // Advance 999ms — still not reconnected
      act(() => {
        vi.advanceTimersByTime(999);
      });
      expect(FakeWebSocket.instances).toHaveLength(1);

      // Advance the final 1ms — reconnect fires
      act(() => {
        vi.advanceTimersByTime(1);
      });

      // A second WebSocket must now exist
      expect(FakeWebSocket.instances).toHaveLength(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("schedules a reconnect after 1000ms on code 1001 (going away)", async () => {
    const adapter = makeAdapter();
    await bootHook(adapter);

    vi.useFakeTimers();
    try {
      await act(async () => {
        FakeWebSocket.instances[0].triggerClose(1001);
      });

      act(() => {
        vi.advanceTimersByTime(999);
      });
      expect(FakeWebSocket.instances).toHaveLength(1);

      act(() => {
        vi.advanceTimersByTime(1);
      });
      expect(FakeWebSocket.instances).toHaveLength(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("schedules a reconnect after 1000ms on code 1011 (server error)", async () => {
    const adapter = makeAdapter();
    await bootHook(adapter);

    vi.useFakeTimers();
    try {
      await act(async () => {
        FakeWebSocket.instances[0].triggerClose(1011);
      });

      act(() => {
        vi.advanceTimersByTime(1000);
      });
      expect(FakeWebSocket.instances).toHaveLength(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("does NOT reconnect on a normal close (code 1000)", async () => {
    const adapter = makeAdapter();
    const { result } = await bootHook(adapter);

    vi.useFakeTimers();
    try {
      await act(async () => {
        FakeWebSocket.instances[0].triggerClose(1000);
      });

      // wsStatus should be "closed" immediately (no reconnect scheduled)
      expect(result.current.wsStatus).toBe("closed");
      expect(result.current.disconnectReason).toBe("other");

      // Advance any timer — no socket should appear
      act(() => {
        vi.advanceTimersByTime(5000);
      });
      expect(FakeWebSocket.instances).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("does NOT reconnect on auth close (code 4001)", async () => {
    const adapter = makeAdapter();
    const { result } = await bootHook(adapter);

    vi.useFakeTimers();
    try {
      await act(async () => {
        FakeWebSocket.instances[0].triggerClose(4001);
      });

      expect(result.current.wsStatus).toBe("closed");
      expect(result.current.disconnectReason).toBe("auth");

      act(() => {
        vi.advanceTimersByTime(5000);
      });
      expect(FakeWebSocket.instances).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("does NOT reconnect on version close (code 1003)", async () => {
    const adapter = makeAdapter();
    const { result } = await bootHook(adapter);

    vi.useFakeTimers();
    try {
      await act(async () => {
        FakeWebSocket.instances[0].triggerClose(1003);
      });

      expect(result.current.wsStatus).toBe("closed");
      expect(result.current.disconnectReason).toBe("version");

      act(() => {
        vi.advanceTimersByTime(5000);
      });
      expect(FakeWebSocket.instances).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("uses exponential backoff: delays increase across successive recoverable closes", async () => {
    const adapter = makeAdapter();
    await bootHook(adapter);

    vi.useFakeTimers();
    try {
      // Attempt 0 → 1000ms delay
      await act(async () => {
        FakeWebSocket.instances[0].triggerClose(1006);
      });
      act(() => {
        vi.advanceTimersByTime(999);
      });
      expect(FakeWebSocket.instances).toHaveLength(1);
      act(() => {
        vi.advanceTimersByTime(1);
      });
      expect(FakeWebSocket.instances).toHaveLength(2);

      // Attempt 1 → 2000ms delay
      await act(async () => {
        FakeWebSocket.instances[1].triggerClose(1006);
      });
      act(() => {
        vi.advanceTimersByTime(1999);
      });
      expect(FakeWebSocket.instances).toHaveLength(2);
      act(() => {
        vi.advanceTimersByTime(1);
      });
      expect(FakeWebSocket.instances).toHaveLength(3);

      // Attempt 2 → 4000ms delay
      await act(async () => {
        FakeWebSocket.instances[2].triggerClose(1006);
      });
      act(() => {
        vi.advanceTimersByTime(3999);
      });
      expect(FakeWebSocket.instances).toHaveLength(3);
      act(() => {
        vi.advanceTimersByTime(1);
      });
      expect(FakeWebSocket.instances).toHaveLength(4);
    } finally {
      vi.useRealTimers();
    }
  });

  it("caps reconnect attempts at RECONNECT_DELAYS_MS.length (5) and then gives up", async () => {
    const adapter = makeAdapter();
    const { result } = await bootHook(adapter);

    vi.useFakeTimers();
    try {
      // Exhaust all 5 attempts (delays: 1000, 2000, 4000, 8000, 16000)
      const delays = [1000, 2000, 4000, 8000, 16000];

      for (let i = 0; i < delays.length; i++) {
        const ws = FakeWebSocket.instances[i];
        await act(async () => {
          ws.triggerClose(1006);
        });
        act(() => {
          vi.advanceTimersByTime(delays[i]);
        });
      }

      // After initial + 5 reconnect sockets = 6 total
      expect(FakeWebSocket.instances).toHaveLength(6);

      // The 6th socket (index 5) closes: attemptsRef.current === 5 === RECONNECT_DELAYS_MS.length
      // So no further reconnect is scheduled → wsStatus = "closed"
      await act(async () => {
        FakeWebSocket.instances[5].triggerClose(1006);
      });

      expect(result.current.wsStatus).toBe("closed");
      expect(result.current.disconnectReason).toBe("recoverable");

      // Advance timers — no new sockets
      act(() => {
        vi.advanceTimersByTime(60000);
      });
      expect(FakeWebSocket.instances).toHaveLength(6);
    } finally {
      vi.useRealTimers();
    }
  });

  it("resets the attempt counter after a successful reconnect (open resets attemptsRef)", async () => {
    const adapter = makeAdapter();
    const { result } = await bootHook(adapter);

    vi.useFakeTimers();
    try {
      // First recoverable close: attempt 0 → delay 1000ms
      await act(async () => {
        FakeWebSocket.instances[0].triggerClose(1006);
      });
      act(() => {
        vi.advanceTimersByTime(1000);
      });
      expect(FakeWebSocket.instances).toHaveLength(2);

      // Open the second socket → resets attemptsRef.current to 0
      await act(async () => {
        FakeWebSocket.instances[1].triggerOpen();
      });
      expect(result.current.wsStatus).toBe("open");

      // Second recoverable close: counter was reset → should again use delay 1000ms
      await act(async () => {
        FakeWebSocket.instances[1].triggerClose(1006);
      });

      // Should NOT reconnect before 1000ms
      act(() => {
        vi.advanceTimersByTime(999);
      });
      expect(FakeWebSocket.instances).toHaveLength(2);

      // After 1000ms total: reconnects at attempt-0 delay again
      act(() => {
        vi.advanceTimersByTime(1);
      });
      expect(FakeWebSocket.instances).toHaveLength(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it("unmounting clears the pending reconnect timer — no socket created after unmount", async () => {
    const adapter = makeAdapter();
    const { result, unmount } = await bootHook(adapter);

    vi.useFakeTimers();
    try {
      // Trigger a recoverable close — timer is now pending
      await act(async () => {
        FakeWebSocket.instances[0].triggerClose(1006);
      });
      expect(result.current.wsStatus).toBe("connecting");

      // Unmount before the timer fires
      act(() => {
        unmount();
      });

      // Advance past the reconnect delay
      act(() => {
        vi.advanceTimersByTime(5000);
      });

      // The timer was cleared on unmount — no second socket
      expect(FakeWebSocket.instances).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });
});
