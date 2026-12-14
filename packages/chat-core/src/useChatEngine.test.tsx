/**
 * Sociable tests for useChatEngine — real hook, real PlatformAdapter, faked WebSocket transport.
 *
 * The WebSocket global is replaced with a controllable fake so the real connectChat code path
 * and the real onFrame handler in useChatEngine are exercised without a live server.
 * fetch is also faked at the global level to satisfy the init() HTTP calls
 * (getTenantConfig, getMe) so the hook can finish connecting.
 *
 * Nothing inside the hook is mocked — only the two true external seams:
 *   1. WebSocket transport (inbound frames + outbound sends)
 *   2. fetch (HTTP calls during init)
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LocalDispatchReply, LocalDispatchRequest, PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { useChatEngine } from "./useChatEngine";

// ---------------------------------------------------------------------------
// Fake WebSocket
// ---------------------------------------------------------------------------

/**
 * FakeWebSocket replaces the global WebSocket constructor.
 * The test gets a reference to the most-recently-created instance via
 * FakeWebSocket.lastInstance, and can:
 *  - Call triggerOpen() to simulate the server accepting the connection
 *  - Call triggerFrame(obj) to push an inbound JSON frame through onmessage
 *  - Inspect sentFrames to see what the hook sent via sendRaw / send
 */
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

  // ---- helpers called by tests ----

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
// Minimal adapter builder — a real object, not a vi.fn() proxy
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
// Fake fetch — returns minimal but valid shapes for the three init() calls
// ---------------------------------------------------------------------------

function makeFakeFetch(): typeof globalThis.fetch {
  return vi.fn((input: string | Request | URL): Promise<Response> => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;

    // getTenantConfig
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
    // getMe (bearer token path)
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
    // fallback — 404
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
// Helpers
// ---------------------------------------------------------------------------

/** Wait for useChatEngine to finish init() and call connect(), making wsStatus === "open". */
async function bootHook(adapter: PlatformAdapter) {
  const onSignOut = vi.fn();
  const { result } = renderHook(() => useChatEngine(onSignOut), {
    wrapper: wrapper(adapter),
  });

  // Wait until the WS is constructed (init() ran)
  await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());

  // Simulate the server accepting the socket
  await act(async () => {
    FakeWebSocket.lastInstance?.triggerOpen();
  });

  await waitFor(() => expect(result.current.wsStatus).toBe("open"));

  // waitFor above guarantees lastInstance is set; safe to cast
  const ws = FakeWebSocket.lastInstance as FakeWebSocket;
  return { result, onSignOut, ws };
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

describe("useChatEngine — local_dispatch_request round-trip (Electron path)", () => {
  it("routes to onLocalDispatch and sends back ok:true local_dispatch_result", async () => {
    const dispatchResult = { rows: [{ id: 42 }] };
    const adapter = makeAdapter({
      onLocalDispatch: (_req: LocalDispatchRequest): Promise<LocalDispatchReply> =>
        Promise.resolve({ ok: true, result: dispatchResult }),
    });

    const { ws } = await bootHook(adapter);

    // Push an inbound local_dispatch_request frame
    await act(async () => {
      ws.triggerFrame({
        type: "local_dispatch_request",
        request_id: "req-001",
        server_id: "id-my-db",
        server_display_name: "my-db",
        tool: "run_query",
        arguments: { q: "SELECT 1" },
        command: "npx",
        args: ["my-db-server"],
        env: { DB_URL: "sqlite:///:memory:" },
      });
    });

    // Give the async dispatch a tick to complete
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });

    // The hook must have sent a local_dispatch_result back via sendRaw
    const resultFrame = ws.sentFrames.find(
      (f) => (f as Record<string, unknown>).type === "local_dispatch_result"
    ) as Record<string, unknown> | undefined;

    expect(resultFrame).toBeDefined();
    expect(resultFrame?.request_id).toBe("req-001");
    expect(resultFrame?.ok).toBe(true);
    expect(resultFrame?.result).toEqual(dispatchResult);
    expect(resultFrame?.error).toBeUndefined();
  });

  it("fails closed with protocol_mismatch when the frame has no server_id", async () => {
    const onLocalDispatch = vi.fn();
    const adapter = makeAdapter({ onLocalDispatch });
    const { ws } = await bootHook(adapter);

    await act(async () => {
      ws.triggerFrame({
        type: "local_dispatch_request",
        request_id: "req-noid",
        server_name: "legacy",
        tool: "t",
        arguments: {},
        command: "npx",
        args: [],
      });
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });

    expect(onLocalDispatch).not.toHaveBeenCalled();
    const resultFrame = ws.sentFrames.find(
      (f) => (f as Record<string, unknown>).type === "local_dispatch_result"
    ) as Record<string, unknown> | undefined;
    expect(resultFrame?.ok).toBe(false);
    expect((resultFrame?.error as { code: string }).code).toBe("protocol_mismatch");
  });

  it("sends ok:false and error.code=exec_error when onLocalDispatch throws", async () => {
    const adapter = makeAdapter({
      onLocalDispatch: (_req: LocalDispatchRequest): Promise<LocalDispatchReply> => {
        throw new Error("spawn ENOENT");
      },
    });

    const { ws } = await bootHook(adapter);

    await act(async () => {
      ws.triggerFrame({
        type: "local_dispatch_request",
        request_id: "req-002",
        server_id: "id-my-db",
        server_display_name: "my-db",
        tool: "run_query",
        arguments: {},
        command: "npx",
        args: [],
      });
    });

    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });

    const resultFrame = ws.sentFrames.find(
      (f) => (f as Record<string, unknown>).type === "local_dispatch_result"
    ) as Record<string, unknown> | undefined;

    expect(resultFrame).toBeDefined();
    expect(resultFrame?.request_id).toBe("req-002");
    expect(resultFrame?.ok).toBe(false);
    const error = resultFrame?.error as { code: string; message: string } | undefined;
    expect(error?.code).toBe("exec_error");
    expect(error?.message).toBe("spawn ENOENT");
  });

  it("sends ok:false and error.code=exec_error when onLocalDispatch rejects", async () => {
    const adapter = makeAdapter({
      onLocalDispatch: (_req: LocalDispatchRequest): Promise<LocalDispatchReply> =>
        Promise.reject(new Error("permission denied")),
    });

    const { ws } = await bootHook(adapter);

    await act(async () => {
      ws.triggerFrame({
        type: "local_dispatch_request",
        request_id: "req-003",
        server_id: "id-secure-db",
        server_display_name: "secure-db",
        tool: "write",
        arguments: {},
        command: "npx",
        args: [],
      });
    });

    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });

    const resultFrame = ws.sentFrames.find(
      (f) => (f as Record<string, unknown>).type === "local_dispatch_result"
    ) as Record<string, unknown> | undefined;

    expect(resultFrame).toBeDefined();
    expect(resultFrame?.ok).toBe(false);
    const error = resultFrame?.error as { code: string; message: string } | undefined;
    expect(error?.code).toBe("exec_error");
    expect(error?.message).toBe("permission denied");
  });

  it("passes all request fields from the frame to onLocalDispatch", async () => {
    let capturedRequest: LocalDispatchRequest | null = null;
    const adapter = makeAdapter({
      onLocalDispatch: (req: LocalDispatchRequest): Promise<LocalDispatchReply> => {
        capturedRequest = req;
        return Promise.resolve({ ok: true, result: null });
      },
    });

    const { ws } = await bootHook(adapter);

    const frame = {
      type: "local_dispatch_request",
      request_id: "req-004",
      server_id: "id-my-server",
      server_display_name: "my-server",
      tool: "do_thing",
      arguments: { key: "value" },
      command: "python",
      args: ["-m", "my_server"],
      env: { PYTHONPATH: "/usr/lib/python3" },
    };

    await act(async () => {
      ws.triggerFrame(frame);
    });

    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });

    expect(capturedRequest).not.toBeNull();
    expect(capturedRequest?.server_id).toBe("id-my-server");
    expect(capturedRequest?.server_display_name).toBe("my-server");
    expect(capturedRequest?.tool).toBe("do_thing");
    expect(capturedRequest?.arguments).toEqual({ key: "value" });
    expect(capturedRequest?.command).toBe("python");
    expect(capturedRequest?.args).toEqual(["-m", "my_server"]);
    expect(capturedRequest?.env).toEqual({ PYTHONPATH: "/usr/lib/python3" });
  });
});

describe("useChatEngine — local_dispatch_request round-trip (web/mobile path: no onLocalDispatch)", () => {
  it("replies ok:false with code=unsupported when adapter has no onLocalDispatch", async () => {
    // Real web/mobile adapter — no onLocalDispatch property
    const adapter = makeAdapter();

    const { ws } = await bootHook(adapter);

    await act(async () => {
      ws.triggerFrame({
        type: "local_dispatch_request",
        request_id: "req-005",
        server_id: "id-local-db",
        server_display_name: "local-db",
        tool: "query",
        arguments: {},
        command: "npx",
        args: [],
      });
    });

    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });

    const resultFrame = ws.sentFrames.find(
      (f) => (f as Record<string, unknown>).type === "local_dispatch_result"
    ) as Record<string, unknown> | undefined;

    expect(resultFrame).toBeDefined();
    expect(resultFrame?.request_id).toBe("req-005");
    expect(resultFrame?.ok).toBe(false);
    const error = resultFrame?.error as { code: string; message: string } | undefined;
    expect(error?.code).toBe("unsupported");
  });

  it("does NOT call any dispatch when there is no onLocalDispatch (no accidental routing)", async () => {
    const adapter = makeAdapter();
    // Confirm onLocalDispatch is truly absent from the real adapter
    expect((adapter as PlatformAdapter).onLocalDispatch).toBeUndefined();

    const { ws } = await bootHook(adapter);

    // Fire two requests — both should get unsupported replies, not errors/undefined
    await act(async () => {
      ws.triggerFrame({
        type: "local_dispatch_request",
        request_id: "req-006a",
        server_id: "id-s",
        server_display_name: "s",
        tool: "t",
        arguments: {},
        command: "c",
        args: [],
      });
      ws.triggerFrame({
        type: "local_dispatch_request",
        request_id: "req-006b",
        server_id: "id-s",
        server_display_name: "s",
        tool: "t",
        arguments: {},
        command: "c",
        args: [],
      });
    });

    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });

    const results = ws.sentFrames.filter(
      (f) => (f as Record<string, unknown>).type === "local_dispatch_result"
    ) as Record<string, unknown>[];

    expect(results).toHaveLength(2);
    expect(results.every((r) => r.ok === false)).toBe(true);
    expect(
      results.every((r) => (r.error as { code: string } | undefined)?.code === "unsupported")
    ).toBe(true);
  });
});

describe("useChatEngine — init and connection lifecycle", () => {
  it("starts in 'connecting' state and transitions to 'open' after WS handshake", async () => {
    const adapter = makeAdapter();
    const { result } = renderHook(() => useChatEngine(vi.fn()), { wrapper: wrapper(adapter) });

    // Initially connecting
    expect(result.current.wsStatus).toBe("connecting");

    // After init + open
    await waitFor(() => expect(FakeWebSocket.lastInstance).not.toBeNull());
    await act(async () => {
      FakeWebSocket.lastInstance?.triggerOpen();
    });

    await waitFor(() => expect(result.current.wsStatus).toBe("open"));
  });

  it("local_dispatch_request frame without request_id is silently ignored", async () => {
    const adapter = makeAdapter({
      onLocalDispatch: (): Promise<LocalDispatchReply> => Promise.resolve({ ok: true }),
    });

    const { ws } = await bootHook(adapter);

    // Missing request_id
    await act(async () => {
      ws.triggerFrame({
        type: "local_dispatch_request",
        // no request_id
        server_id: "id-s",
        server_display_name: "s",
        tool: "t",
        arguments: {},
        command: "c",
        args: [],
      });
    });

    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });

    // Nothing sent back — the early-return guard fires
    expect(
      ws.sentFrames.filter((f) => (f as Record<string, unknown>).type === "local_dispatch_result")
    ).toHaveLength(0);
  });
});

describe("useChatEngine — streamed chunks match the turn by the echoed id", () => {
  async function sendOne(text: string) {
    const { result, ws } = await bootHook(makeAdapter());
    await act(async () => {
      result.current.setInputText(text);
    });
    await act(async () => {
      result.current.handleSend();
    });
    const chatFrame = ws.sentFrames.find(
      (f) => typeof f === "object" && f !== null && "message" in (f as object)
    ) as Record<string, unknown>;
    return { result, ws, chatFrame };
  }

  it("sends the turn's own id as client_turn_id", async () => {
    const { result, chatFrame } = await sendOne("hello");
    expect(chatFrame.client_turn_id).toBe(result.current.turns[0].id);
  });

  it("appends a text_chunk carrying the echoed id, drops one with another id, response replaces", async () => {
    const { result, ws, chatFrame } = await sendOne("hello");
    const echoed = chatFrame.client_turn_id as string;
    expect(echoed).toBe(result.current.turns[0].id);

    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: echoed, content: "Renewal is " });
      ws.triggerFrame({ type: "text_chunk", turn_id: "some-other-turn", content: "STALE " });
      ws.triggerFrame({ type: "text_chunk", turn_id: echoed, content: "in March" });
    });
    expect(result.current.turns[0].responseText).toBe("Renewal is in March");
    expect(result.current.turns[0].status).toBe("pending");

    await act(async () => {
      ws.triggerFrame({ type: "response", turn_id: echoed, content: "Renewal is in March." });
    });
    expect(result.current.turns[0].responseText).toBe("Renewal is in March.");
    expect(result.current.turns[0].status).toBe("done");
  });
});
