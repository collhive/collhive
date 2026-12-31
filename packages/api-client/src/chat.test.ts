/**
 * Tests for connectChat — WebSocket URL construction with token / CSRF, and send() frames (incl. the per-turn debug field).
 *
 * We spy on the global WebSocket constructor so no real socket is opened.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { connectChat } from "./chat";
import type { ClientConfig } from "./types";

function makeConfig(overrides: Partial<ClientConfig> = {}): ClientConfig {
  return {
    baseUrl: "http://localhost:8000",
    getToken: () => null,
    ...overrides,
  };
}

// Minimal WebSocket stub that records the URL it was constructed with.
class StubWebSocket {
  static lastUrl: string | null = null;
  static last: StubWebSocket | null = null;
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

describe("connectChat — WebSocket URL building", () => {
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

  it("builds a ws:// URL from an http:// baseUrl", () => {
    connectChat(makeConfig({ baseUrl: "http://localhost:8000" }), { onFrame: vi.fn() });
    expect(StubWebSocket.lastUrl).toMatch(/^ws:\/\/localhost:8000\/ws\/chat/);
  });

  it("builds a wss:// URL from an https:// baseUrl", () => {
    connectChat(makeConfig({ baseUrl: "https://collhive.acme.com" }), { onFrame: vi.fn() });
    expect(StubWebSocket.lastUrl).toMatch(/^wss:\/\/collhive\.acme\.com\/ws\/chat/);
  });

  it("strips a trailing slash from baseUrl", () => {
    connectChat(makeConfig({ baseUrl: "http://localhost:8000/" }), { onFrame: vi.fn() });
    expect(StubWebSocket.lastUrl).toBe("ws://localhost:8000/ws/chat");
  });

  it("keeps the token out of the URL and sends it as the first frame on every open", () => {
    const onOpen = vi.fn();
    connectChat(makeConfig({ getToken: () => "tok123" }), { onFrame: vi.fn(), onOpen });
    expect(StubWebSocket.lastUrl).toBe("ws://localhost:8000/ws/chat");
    expect(StubWebSocket.last?.sentMessages).toEqual([]);
    StubWebSocket.last?.onopen?.();
    expect(StubWebSocket.last?.sentMessages.map((m) => JSON.parse(m))).toEqual([
      { type: "auth", token: "tok123" },
    ]);
    expect(onOpen).toHaveBeenCalledTimes(1);

    // A reconnect is a new connection: it authenticates again.
    connectChat(makeConfig({ getToken: () => "tok456" }), { onFrame: vi.fn() });
    StubWebSocket.last?.onopen?.();
    expect(StubWebSocket.last?.sentMessages.map((m) => JSON.parse(m))).toEqual([
      { type: "auth", token: "tok456" },
    ]);
  });

  it("sends no auth frame for the cookie session (csrf only)", () => {
    connectChat(makeConfig({ getToken: () => null, getCsrfToken: () => "csrf-xyz" }), {
      onFrame: vi.fn(),
    });
    StubWebSocket.last?.onopen?.();
    expect(StubWebSocket.last?.sentMessages).toEqual([]);
  });

  it("appends ?csrf=... when no token but getCsrfToken returns a value", () => {
    connectChat(makeConfig({ getToken: () => null, getCsrfToken: () => "csrf-xyz" }), {
      onFrame: vi.fn(),
    });
    expect(StubWebSocket.lastUrl).toContain("?csrf=csrf-xyz");
  });

  it("never puts debug in the URL — it is requested per turn, in the frame", () => {
    connectChat(makeConfig({ getToken: () => "tok" }), { onFrame: vi.fn() });
    expect(StubWebSocket.lastUrl).not.toContain("debug");
  });

  it("no query string when no token and no csrf", () => {
    connectChat(makeConfig({ getToken: () => null }), { onFrame: vi.fn() });
    expect(StubWebSocket.lastUrl).toBe("ws://localhost:8000/ws/chat");
  });
});

describe("connectChat — send() JSON serialisation", () => {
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
  });

  afterEach(() => {
    globalThis.WebSocket = originalWS;
  });

  it("send() includes message and detailed_view fields", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.send("Hello world", true);
    expect(stubInstance.sentMessages).toHaveLength(1);
    const parsed = JSON.parse(stubInstance.sentMessages[0]);
    expect(parsed.message).toBe("Hello world");
    expect(parsed.detailed_view).toBe(true);
  });

  it("send() includes conversation_id when provided", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.send("Hi", false, "conv-abc");
    const parsed = JSON.parse(stubInstance.sentMessages[0]);
    expect(parsed.conversation_id).toBe("conv-abc");
  });

  it("send() omits conversation_id when not provided", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.send("Hi", false);
    const parsed = JSON.parse(stubInstance.sentMessages[0]);
    expect(parsed.conversation_id).toBeUndefined();
  });

  it("send() carries client_turn_id when given, omits it otherwise", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.send("Hi", false, undefined, undefined, undefined, "turn-123");
    conn.send("Hi again", false);
    expect(JSON.parse(stubInstance.sentMessages[0]).client_turn_id).toBe("turn-123");
    expect(JSON.parse(stubInstance.sentMessages[1]).client_turn_id).toBeUndefined();
  });

  it("send() carries debug: true only when asked for this turn", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.send("On", false, undefined, undefined, undefined, "t1", { debug: true });
    conn.send("Off", false, undefined, undefined, undefined, "t2", { debug: false });
    conn.send("Default", false);
    expect(JSON.parse(stubInstance.sentMessages[0]).debug).toBe(true);
    expect(JSON.parse(stubInstance.sentMessages[1]).debug).toBeUndefined();
    expect(JSON.parse(stubInstance.sentMessages[2]).debug).toBeUndefined();
  });

  it("send() carries retry_of when given, omits it otherwise", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.send("Hi", false, "conv-1", undefined, undefined, "turn-1", {
      retryOf: "msg-1",
      debug: true,
    });
    conn.send("Hi again", false, "conv-1");
    expect(JSON.parse(stubInstance.sentMessages[0]).retry_of).toBe("msg-1");
    expect(JSON.parse(stubInstance.sentMessages[0]).debug).toBe(true);
    expect(JSON.parse(stubInstance.sentMessages[1]).retry_of).toBeUndefined();
  });

  it("send() carries resume_of when given, omits it otherwise", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.send("", false, "conv-1", undefined, undefined, "turn-1", { resumeOf: "msg-1" });
    conn.send("Hi again", false, "conv-1");
    const first = JSON.parse(stubInstance.sentMessages[0]);
    expect(first.resume_of).toBe("msg-1");
    expect(first.retry_of).toBeUndefined();
    expect(JSON.parse(stubInstance.sentMessages[1]).resume_of).toBeUndefined();
  });

  it("send() names uploaded files in attachment_ids, omitting it when there are none", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.send("Hi", false, "conv-1", undefined, undefined, "t1", {
      attachmentIds: ["a1", "a2"],
    });
    conn.send("Hi", false, "conv-1", undefined, undefined, "t2", { attachmentIds: [] });
    expect(JSON.parse(stubInstance.sentMessages[0]).attachment_ids).toEqual(["a1", "a2"]);
    expect(JSON.parse(stubInstance.sentMessages[1]).attachment_ids).toBeUndefined();
  });

  it("sendRaw() sends the frame as-is", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.sendRaw({ type: "local_dispatch_result", request_id: "r1", ok: true });
    const parsed = JSON.parse(stubInstance.sentMessages[0]);
    expect(parsed.type).toBe("local_dispatch_result");
    expect(parsed.request_id).toBe("r1");
    expect(parsed.ok).toBe(true);
  });

  // Persona selection is sent only on the first turn (no
  // conversationId yet), never on a later one.
  it("send() includes persona_ids when provided and no conversationId (first turn)", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.send("Hello", false, undefined, ["p1", "p2"]);
    const parsed = JSON.parse(stubInstance.sentMessages[0]);
    expect(parsed.persona_ids).toEqual(["p1", "p2"]);
  });

  it("send() omits persona_ids when a conversationId is already present (later turn)", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.send("Hello", false, "conv-abc", ["p1", "p2"]);
    const parsed = JSON.parse(stubInstance.sentMessages[0]);
    expect(parsed.persona_ids).toBeUndefined();
  });

  it("send() omits persona_ids when not provided", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.send("Hello", false);
    const parsed = JSON.parse(stubInstance.sentMessages[0]);
    expect(parsed.persona_ids).toBeUndefined();
  });

  // An invoked skill rides on any turn, first or later.
  it("send() includes skill_id when provided, on a later turn too", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.send("Hello", false, "conv-abc", undefined, "skill-1");
    const parsed = JSON.parse(stubInstance.sentMessages[0]);
    expect(parsed.skill_id).toBe("skill-1");
  });

  it("send() omits skill_id when not provided", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.send("Hello", false, "conv-abc");
    const parsed = JSON.parse(stubInstance.sentMessages[0]);
    expect("skill_id" in parsed).toBe(false);
  });

  it("send() omits persona_ids when an empty array is provided", () => {
    const conn = connectChat(makeConfig(), { onFrame: vi.fn() });
    conn.send("Hello", false, undefined, []);
    const parsed = JSON.parse(stubInstance.sentMessages[0]);
    expect(parsed.persona_ids).toBeUndefined();
  });
});
