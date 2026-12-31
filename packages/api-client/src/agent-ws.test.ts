/**
 * Tests for connectAdminAgent — confirm_request/confirm_reply round-trip
 * URL construction / other frame types are exercised
 * indirectly through apps/admin's useAdminAgent.test.tsx; this file covers the
 * api-client transport in isolation, mirroring chat.test.ts's style.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { connectAdminAgent } from "./agent-ws";
import type { ClientConfig } from "./types";

function makeConfig(overrides: Partial<ClientConfig> = {}): ClientConfig {
  return {
    baseUrl: "http://localhost:8000",
    getToken: () => "tok",
    ...overrides,
  };
}

class StubWebSocket {
  static lastUrl: string | null = null;
  static last: StubWebSocket | null = null;
  readyState = 1; // OPEN
  onopen: (() => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  onclose: ((e: CloseEvent) => void) | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  sentMessages: string[] = [];

  constructor(url: string) {
    StubWebSocket.lastUrl = url;
    StubWebSocket.last = this;
  }
  send(data: string) {
    this.sentMessages.push(data);
  }
  close() {}
}
// Mirror the real WebSocket readyState constants used by agent-ws.ts.
(StubWebSocket as unknown as { OPEN: number }).OPEN = 1;

describe("connectAdminAgent — confirm_request / confirm_reply", () => {
  let originalWS: typeof WebSocket;
  let stubInstance: StubWebSocket;

  beforeEach(() => {
    originalWS = globalThis.WebSocket;
    // biome-ignore lint/suspicious/noExplicitAny: replacing the global for test purposes
    (globalThis as any).WebSocket = class extends StubWebSocket {
      constructor(url: string) {
        super(url);
        stubInstance = this;
      }
    };
    (globalThis.WebSocket as unknown as { OPEN: number }).OPEN = 1;
  });

  afterEach(() => {
    globalThis.WebSocket = originalWS;
  });

  it("routes a confirm_request frame to onConfirmRequest", () => {
    const onConfirmRequest = vi.fn();
    connectAdminAgent(makeConfig(), { onConfirmRequest });

    stubInstance.onmessage?.({
      data: JSON.stringify({
        type: "confirm_request",
        request_id: "req-1",
        tool: "delete_skill",
        arguments: { skill_id: "abc" },
      }),
    } as MessageEvent);

    expect(onConfirmRequest).toHaveBeenCalledWith({
      request_id: "req-1",
      tool: "delete_skill",
      arguments: { skill_id: "abc" },
    });
  });

  it("forwards the structured details of a confirm_request", () => {
    const onConfirmRequest = vi.fn();
    connectAdminAgent(makeConfig(), { onConfirmRequest });
    const details = {
      columns: ["Model", "Field"],
      rows: [["vendor/alpha", "Context window"]],
      notes: ["vendor/gone: not found at the provider"],
    };

    stubInstance.onmessage?.({
      data: JSON.stringify({
        type: "confirm_request",
        request_id: "req-3",
        tool: "refresh_models_from_provider",
        arguments: {},
        details,
      }),
    } as MessageEvent);

    expect(onConfirmRequest).toHaveBeenCalledWith({
      request_id: "req-3",
      tool: "refresh_models_from_provider",
      arguments: {},
      details,
    });
  });

  it("defaults arguments to {} when the frame omits it", () => {
    const onConfirmRequest = vi.fn();
    connectAdminAgent(makeConfig(), { onConfirmRequest });

    stubInstance.onmessage?.({
      data: JSON.stringify({ type: "confirm_request", request_id: "req-2", tool: "noop" }),
    } as MessageEvent);

    expect(onConfirmRequest).toHaveBeenCalledWith({
      request_id: "req-2",
      tool: "noop",
      arguments: {},
    });
  });

  it("sendConfirmReply() sends a confirm_reply frame with request_id and approved", () => {
    const conn = connectAdminAgent(makeConfig(), {});
    conn.sendConfirmReply("req-1", true);

    expect(stubInstance.sentMessages).toHaveLength(1);
    expect(JSON.parse(stubInstance.sentMessages[0])).toEqual({
      type: "confirm_reply",
      request_id: "req-1",
      approved: true,
    });
  });

  it("sendConfirmReply() no-ops when the socket is not open", () => {
    const conn = connectAdminAgent(makeConfig(), {});
    stubInstance.readyState = 3; // CLOSED
    conn.sendConfirmReply("req-1", false);

    expect(stubInstance.sentMessages).toHaveLength(0);
  });
});

describe("connectAdminAgent — token transport", () => {
  let originalWS: typeof WebSocket;

  beforeEach(() => {
    originalWS = globalThis.WebSocket;
    // biome-ignore lint/suspicious/noExplicitAny: replacing the global for test purposes
    (globalThis as any).WebSocket = StubWebSocket;
    StubWebSocket.lastUrl = null;
  });

  afterEach(() => {
    globalThis.WebSocket = originalWS;
  });

  it("keeps the token out of the URL and sends it as the first frame on every open", () => {
    const onOpen = vi.fn();
    connectAdminAgent(makeConfig({ getToken: () => "tok-a" }), { onOpen });
    expect(StubWebSocket.lastUrl).toBe("ws://localhost:8000/ws/admin/agent");
    StubWebSocket.last?.onopen?.();
    expect(StubWebSocket.last?.sentMessages.map((m) => JSON.parse(m))).toEqual([
      { type: "auth", token: "tok-a" },
    ]);
    expect(onOpen).toHaveBeenCalledTimes(1);

    // A reconnect is a new connection: it authenticates again.
    connectAdminAgent(makeConfig({ getToken: () => "tok-b" }), {});
    StubWebSocket.last?.onopen?.();
    expect(StubWebSocket.last?.sentMessages.map((m) => JSON.parse(m))).toEqual([
      { type: "auth", token: "tok-b" },
    ]);
  });

  it("sends no auth frame without a token", () => {
    connectAdminAgent(makeConfig({ getToken: () => null }), {});
    StubWebSocket.last?.onopen?.();
    expect(StubWebSocket.last?.sentMessages).toEqual([]);
  });
});
