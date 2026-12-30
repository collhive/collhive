/**
 * Sociable test for useAdminAgent's WebSocket client (WS).
 *
 * The "unit" under test is the cluster: useAdminAgent -> useClient (real
 * AuthProvider + api-client) -> connectAdminAgent (real, packages/api-client)
 * -> the real onAction handler -> useAgentActions -> router.push (a
 * next/navigation seam). Only the true external seams are mocked:
 *   - `fetch`      — the initial GET /api/admin/agent/conversation hydration call
 *   - `WebSocket`  — the browser transport connectAdminAgent opens
 *   - next/navigation — router.push is a browser-navigation seam unavailable in jsdom
 *
 * Mirrors chat-core's useChatEngine WS test approach (a faked global
 * WebSocket driving the real hook) WITHOUT importing chat-core — apps/admin
 * does not depend on it (the admin portal gets its own
 * lean WS client, not the employee chat engine).
 */

import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider, useAuth } from "@/lib/auth";
import { useAdminAgent } from "./useAdminAgent";

// A stable router object is required: useClient()'s useMemo deps include
// `router` itself (not just `push`); a factory returning a fresh object per
// call makes `client` a new reference every render, sending useAdminAgent's
// `useEffect(..., [client])` WS-connect effect into an infinite reconnect
// loop — an unstable mock identity in a useMemo/useEffect dependency chain,
// the classic cause of a "JavaScript heap out of memory" vitest failure
// (see docs/claude-roles/CLAUDE-CODER.md's Testing section).
const mockRouter = { push: vi.fn() };
vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => mockRouter),
}));

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown): Response {
  return new Response(JSON.stringify(data), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

// ── Fake WebSocket (the only transport seam connectAdminAgent touches) ────────

class FakeWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  static instances: FakeWebSocket[] = [];

  readyState = FakeWebSocket.CONNECTING;
  url: string;
  sent: string[] = [];
  /** The first-frame auth tokens this socket sent (kept out of `sent`, which holds turn frames). */
  authTokens: string[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onerror: ((event: unknown) => void) | null = null;
  onclose: ((event: { code?: number }) => void) | null = null;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }

  send(data: string) {
    if (this.readyState !== FakeWebSocket.OPEN) {
      throw new Error("FakeWebSocket: send() called while not OPEN");
    }
    const frame = JSON.parse(data) as { type?: string; token?: string };
    if (frame.type === "auth") {
      this.authTokens.push(frame.token ?? "");
      return;
    }
    this.sent.push(data);
  }

  close() {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code: 1000 });
  }

  // Test-only helpers simulating the server side.
  simulateOpen() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  simulateMessage(frame: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(frame) });
  }
}

function wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

/** Wait for (and return) the first WS instance (a token-less socket is never opened). */
async function waitForAuthenticatedSocket(): Promise<FakeWebSocket> {
  await waitFor(() => expect(FakeWebSocket.instances.length).toBeGreaterThan(0));
  return FakeWebSocket.instances[0];
}

/** Wait for (and return) the socket opened after the first one (a reconnect). */
async function waitForReconnectedSocket(): Promise<FakeWebSocket> {
  await waitFor(() => expect(FakeWebSocket.instances.length).toBeGreaterThan(1));
  return FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
}

beforeEach(() => {
  FakeWebSocket.instances = [];
  vi.stubGlobal("WebSocket", FakeWebSocket);
  mockRouter.push.mockReset();
  fetchStub.mockReset();
  // A fresh Response per call: a body can be read once, and a second history
  // load must not get an already-used one.
  fetchStub.mockImplementation(async () =>
    jsonResponse({ id: "conv-1", created_at: new Date().toISOString(), messages: [] })
  );
  localStorage.setItem("collhive_token", "test-admin-token");
});

describe("useAdminAgent WebSocket transport", () => {
  it("opens the admin agent socket with the bearer token in the query string", async () => {
    renderHook(() => useAdminAgent(), { wrapper });

    const ws = await waitForAuthenticatedSocket();
    expect(ws.url).toBe("ws://localhost:8000/ws/admin/agent");
    expect(ws.url).not.toContain("token");
  });

  it("sends the bearer token as the first frame on open, and again on a reconnect", async () => {
    const { result } = renderHook(() => ({ agent: useAdminAgent(), auth: useAuth() }), {
      wrapper,
    });
    const ws = await waitForAuthenticatedSocket();
    expect(ws.authTokens).toEqual([]);
    act(() => ws.simulateOpen());
    expect(ws.authTokens).toEqual(["test-admin-token"]);

    act(() => result.current.auth.setToken("refreshed-token"));
    const ws2 = await waitForReconnectedSocket();
    expect(ws2.url).not.toContain("token");
    act(() => ws2.simulateOpen());
    expect(ws2.authTokens).toEqual(["refreshed-token"]);
  });

  it("sends the prompt frame and routes text/action/done frames back to the turn", async () => {
    const { result } = renderHook(() => useAdminAgent(), { wrapper });

    const ws = await waitForAuthenticatedSocket();
    act(() => ws.simulateOpen());
    await waitFor(() => expect(result.current.ready).toBe(true));

    act(() => {
      result.current.send("hello assistant", { detailed: true });
    });

    await waitFor(() => expect(ws.sent).toHaveLength(1));
    expect(JSON.parse(ws.sent[0])).toEqual({
      type: "prompt",
      prompt: "hello assistant",
      detailed: true,
      debug: false,
    });
    expect(result.current.isStreaming).toBe(true);

    act(() => ws.simulateMessage({ type: "text", content: "Hi there." }));
    act(() =>
      ws.simulateMessage({
        type: "action",
        action_type: "navigate_to",
        route: "/admin/automations",
      })
    );
    act(() => ws.simulateMessage({ type: "done" }));

    // onAction -> useAgentActions -> router.push (real code path, mocked seam)
    expect(mockRouter.push).toHaveBeenCalledWith("/admin/automations");

    await waitFor(() => expect(result.current.isStreaming).toBe(false));
    const turn = result.current.turns.at(-1);
    expect(turn?.userText).toBe("hello assistant");
    expect(turn?.responseText).toBe("Hi there.");
    expect(turn?.status).toBe("done");
    expect(turn?.actions).toEqual([
      { type: "action", action_type: "navigate_to", route: "/admin/automations" },
    ]);
  });

  it("marks a turn whose answer ended on the model's output limit", async () => {
    const { result } = renderHook(() => useAdminAgent(), { wrapper });
    const ws = await waitForAuthenticatedSocket();
    act(() => ws.simulateOpen());
    await waitFor(() => expect(result.current.ready).toBe(true));

    act(() => {
      result.current.send("list the blocks", {});
    });
    await waitFor(() => expect(ws.sent).toHaveLength(1));
    act(() =>
      ws.simulateMessage({ type: "text", content: "There are three blocks and", cut_off: true })
    );
    act(() => ws.simulateMessage({ type: "done" }));
    await waitFor(() => expect(result.current.isStreaming).toBe(false));
    expect(result.current.turns.at(-1)?.responseText).toBe("There are three blocks and");
    expect(result.current.turns.at(-1)?.cutOff).toBe(true);
    expect(result.current.turns.at(-1)?.cutOffReason).toBe("length");

    // The next answer is whole: no marker.
    act(() => {
      result.current.send("and now?", {});
    });
    await waitFor(() => expect(ws.sent).toHaveLength(2));
    act(() => ws.simulateMessage({ type: "text", content: "Done." }));
    act(() => ws.simulateMessage({ type: "done" }));
    await waitFor(() => expect(result.current.isStreaming).toBe(false));
    expect(result.current.turns.at(-1)?.cutOff).toBeUndefined();
    expect(result.current.turns.at(-1)?.cutOffReason).toBeUndefined();

    // A context-window stop carries its reason.
    act(() => {
      result.current.send("once more", {});
    });
    await waitFor(() => expect(ws.sent).toHaveLength(3));
    act(() =>
      ws.simulateMessage({
        type: "text",
        content: "Half",
        cut_off: true,
        cut_off_reason: "context_window",
      })
    );
    act(() => ws.simulateMessage({ type: "done" }));
    await waitFor(() => expect(result.current.isStreaming).toBe(false));
    expect(result.current.turns.at(-1)?.cutOffReason).toBe("context_window");
  });

  it("routes trace_event frames onto the turn", async () => {
    const { result } = renderHook(() => useAdminAgent(), { wrapper });

    const ws = await waitForAuthenticatedSocket();
    act(() => ws.simulateOpen());
    await waitFor(() => expect(result.current.ready).toBe(true));

    act(() => {
      result.current.send("what tools exist?", { detailed: true });
    });
    await waitFor(() => expect(ws.sent).toHaveLength(1));

    act(() =>
      ws.simulateMessage({
        type: "trace_event",
        event_type: "tool_result",
        sequence: 0,
        actor: "admin_agent",
        payload: { tool: "list_x" },
      })
    );
    act(() => ws.simulateMessage({ type: "done" }));

    await waitFor(() => expect(result.current.isStreaming).toBe(false));
    const turn = result.current.turns.at(-1);
    expect(turn?.traceEvents).toEqual([
      { event_type: "tool_result", sequence: 0, actor: "admin_agent", payload: { tool: "list_x" } },
    ]);
  });

  it("attaches a confirm_request frame to the turn and clears it on respondConfirm", async () => {
    const { result } = renderHook(() => useAdminAgent(), { wrapper });

    const ws = await waitForAuthenticatedSocket();
    act(() => ws.simulateOpen());
    await waitFor(() => expect(result.current.ready).toBe(true));

    act(() => {
      result.current.send("delete the foo skill", {});
    });
    await waitFor(() => expect(ws.sent).toHaveLength(1));

    act(() =>
      ws.simulateMessage({
        type: "confirm_request",
        request_id: "req-1",
        tool: "delete_skill",
        arguments: { skill_id: "abc-123" },
      })
    );

    await waitFor(() => {
      const turn = result.current.turns.at(-1);
      expect(turn?.pendingConfirm).toEqual({
        requestId: "req-1",
        tool: "delete_skill",
        arguments: { skill_id: "abc-123" },
      });
    });

    const turnId = result.current.turns.at(-1)?.id;
    if (!turnId) throw new Error("turn not found");

    act(() => {
      result.current.respondConfirm(turnId, "req-1", true);
    });

    await waitFor(() => expect(ws.sent).toHaveLength(2));
    expect(JSON.parse(ws.sent[1])).toEqual({
      type: "confirm_reply",
      request_id: "req-1",
      approved: true,
    });

    await waitFor(() => {
      const turn = result.current.turns.at(-1);
      expect(turn?.pendingConfirm).toBeUndefined();
    });
  });

  it("surfaces an error frame on the turn without leaving isStreaming stuck", async () => {
    const { result } = renderHook(() => useAdminAgent(), { wrapper });

    const ws = await waitForAuthenticatedSocket();
    act(() => ws.simulateOpen());
    await waitFor(() => expect(result.current.ready).toBe(true));

    act(() => {
      result.current.send("boom", {});
    });
    await waitFor(() => expect(ws.sent).toHaveLength(1));

    act(() => ws.simulateMessage({ type: "error", detail: "Something went wrong" }));

    await waitFor(() => expect(result.current.isStreaming).toBe(false));
    const turn = result.current.turns.at(-1);
    expect(turn?.status).toBe("error");
    expect(turn?.errorDetail).toBe("Something went wrong");
  });

  it("sends the ids of the attached files with the prompt and shows their chips on the turn", async () => {
    const { result } = renderHook(() => useAdminAgent(), { wrapper });
    const ws = await waitForAuthenticatedSocket();
    act(() => ws.simulateOpen());
    await waitFor(() => expect(result.current.ready).toBe(true));

    const chip = {
      id: "f1",
      token: "<attachment:1>",
      name: "smb.zip",
      size: 2048,
      contentType: "application/zip",
    };
    act(() => {
      result.current.send("import this", { files: [chip] });
    });
    await waitFor(() => expect(ws.sent).toHaveLength(1));
    expect(JSON.parse(ws.sent[0])).toMatchObject({ prompt: "import this", file_ids: ["f1"] });
    expect(result.current.turns.at(-1)?.userFiles).toEqual([chip]);

    // A turn without files carries no file_ids at all.
    act(() => ws.simulateMessage({ type: "done" }));
    act(() => {
      result.current.send("thanks", {});
    });
    await waitFor(() => expect(ws.sent).toHaveLength(2));
    expect(JSON.parse(ws.sent[1])).not.toHaveProperty("file_ids");
  });

  it("collects the files a tool produced onto the turn's answer", async () => {
    const { result } = renderHook(() => useAdminAgent(), { wrapper });
    const ws = await waitForAuthenticatedSocket();
    act(() => ws.simulateOpen());
    await waitFor(() => expect(result.current.ready).toBe(true));
    act(() => {
      result.current.send("export it", {});
    });
    await waitFor(() => expect(ws.sent).toHaveLength(1));
    act(() => ws.simulateMessage({ type: "text", content: "Exported." }));
    act(() =>
      ws.simulateMessage({
        type: "file",
        id: "f9",
        token: "<attachment:3>",
        name: "shares-1.0.0.zip",
        content_type: "application/zip",
        size: 900,
        direction: "download",
      })
    );
    act(() => ws.simulateMessage({ type: "done" }));
    await waitFor(() => expect(result.current.isStreaming).toBe(false));
    expect(result.current.turns.at(-1)?.files).toEqual([
      {
        id: "f9",
        token: "<attachment:3>",
        name: "shares-1.0.0.zip",
        size: 900,
        contentType: "application/zip",
      },
    ]);
  });

  it("hydrates the files of the stored conversation onto both sides of a turn", async () => {
    const file = (id: string, direction: string, extra = {}) => ({
      id,
      number: 1,
      token: "<attachment:1>",
      direction,
      name: `${id}.zip`,
      content_type: "application/zip",
      size: 10,
      expired: false,
      ...extra,
    });
    fetchStub.mockResolvedValue(
      jsonResponse({
        id: "conv-1",
        created_at: new Date().toISOString(),
        messages: [
          {
            id: "m1",
            sequence: 1,
            role: "user",
            content: "import",
            agent_actions: null,
            draft_data: null,
            trace_events: null,
            files: [file("up", "upload")],
            created_at: new Date().toISOString(),
          },
          {
            id: "m2",
            sequence: 2,
            role: "assistant",
            content: "Done",
            agent_actions: null,
            draft_data: null,
            trace_events: null,
            files: [file("down", "download", { expired: true })],
            created_at: new Date().toISOString(),
          },
        ],
      })
    );
    const { result } = renderHook(() => useAdminAgent(), { wrapper });
    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    const turn = result.current.turns[0];
    expect(turn.userFiles?.map((f) => f.id)).toEqual(["up"]);
    expect(turn.files?.map((f) => [f.id, f.expired])).toEqual([["down", true]]);
  });

  it("keeps a failed turn's produced files on that turn, in the same place as after a reload", async () => {
    const { result } = renderHook(() => useAdminAgent(), { wrapper });
    const ws = await waitForAuthenticatedSocket();
    act(() => ws.simulateOpen());
    await waitFor(() => expect(result.current.ready).toBe(true));
    act(() => {
      result.current.send("export it", {});
    });
    await waitFor(() => expect(ws.sent).toHaveLength(1));
    act(() =>
      ws.simulateMessage({
        type: "file",
        id: "f1",
        token: "<attachment:1>",
        name: "half.zip",
        content_type: "application/zip",
        size: 2,
        direction: "download",
      })
    );
    act(() => ws.simulateMessage({ type: "error", detail: "the model fell over" }));
    await waitFor(() => expect(result.current.isStreaming).toBe(false));
    const turn = result.current.turns.at(-1);
    expect(turn?.status).toBe("error");
    expect(turn?.files?.map((f) => f.id)).toEqual(["f1"]);
    expect(turn?.userFiles).toBeUndefined();
  });
});

describe("useAdminAgent readiness", () => {
  it("is ready only once the socket is open and the history has loaded; a send before that does nothing", async () => {
    let resolveHistory: (r: Response) => void = () => {};
    fetchStub.mockReturnValue(new Promise<Response>((res) => (resolveHistory = res)));
    const { result } = renderHook(() => useAdminAgent(), { wrapper });
    const ws = await waitForAuthenticatedSocket();
    expect(result.current.ready).toBe(false);

    // Socket open, history still loading: not ready, the prompt is declined.
    act(() => ws.simulateOpen());
    expect(result.current.ready).toBe(false);
    let accepted = true;
    act(() => {
      accepted = result.current.send("too early", {});
    });
    expect(accepted).toBe(false);
    expect(result.current.turns).toHaveLength(0);
    expect(ws.sent).toHaveLength(0);

    await act(async () => {
      resolveHistory(jsonResponse({ id: "c", created_at: "2026-01-01T00:00:00Z", messages: [] }));
    });
    await waitFor(() => expect(result.current.ready).toBe(true));

    act(() => {
      accepted = result.current.send("on time", {});
    });
    expect(accepted).toBe(true);
    expect(result.current.turns.map((t) => t.userText)).toEqual(["on time"]);
    expect(ws.sent).toHaveLength(1);
  });

  it("is ready after a failed history load, and not ready while the socket is closed", async () => {
    fetchStub.mockRejectedValue(new Error("network"));
    const { result } = renderHook(() => useAdminAgent(), { wrapper });
    const ws = await waitForAuthenticatedSocket();
    act(() => ws.simulateOpen());
    await waitFor(() => expect(result.current.ready).toBe(true));

    act(() => {
      ws.readyState = FakeWebSocket.CLOSED;
      ws.onclose?.({ code: 1006 });
    });
    expect(result.current.ready).toBe(false);
  });
});

describe("useAdminAgent history reload on a token change", () => {
  const saved = [
    {
      id: "m1",
      sequence: 1,
      role: "user",
      content: "first",
      agent_actions: null,
      draft_data: null,
      trace_events: null,
      files: [],
      created_at: "2026-01-01T00:00:00Z",
    },
    {
      id: "m2",
      sequence: 2,
      role: "assistant",
      content: "answer",
      agent_actions: null,
      draft_data: null,
      trace_events: null,
      files: [],
      created_at: "2026-01-01T00:00:01Z",
    },
  ];

  it("shows each turn exactly once after the token is refreshed", async () => {
    fetchStub.mockImplementation(async () =>
      jsonResponse({ id: "conv-1", created_at: "2026-01-01T00:00:00Z", messages: saved })
    );
    const { result } = renderHook(() => ({ agent: useAdminAgent(), auth: useAuth() }), {
      wrapper,
    });
    const ws = await waitForAuthenticatedSocket();
    act(() => ws.simulateOpen());
    await waitFor(() => expect(result.current.agent.ready).toBe(true));
    expect(result.current.agent.turns.map((t) => t.userText)).toEqual(["first"]);

    act(() => result.current.auth.setToken("refreshed-token"));
    const ws2 = await waitForReconnectedSocket();
    act(() => ws2?.simulateOpen());
    await waitFor(() => expect(result.current.agent.ready).toBe(true));
    expect(result.current.agent.turns.map((t) => t.userText)).toEqual(["first"]);
  });

  it("ends a turn that was streaming when the token is refreshed as an error, and frees the composer", async () => {
    const { result } = renderHook(() => ({ agent: useAdminAgent(), auth: useAuth() }), {
      wrapper,
    });
    const ws = await waitForAuthenticatedSocket();
    act(() => ws.simulateOpen());
    await waitFor(() => expect(result.current.agent.ready).toBe(true));
    act(() => {
      result.current.agent.send("in flight", {});
    });
    expect(result.current.agent.isStreaming).toBe(true);
    act(() => result.current.auth.setToken("refreshed-token"));
    await waitForReconnectedSocket();
    await act(async () => {});
    // The saved copy (empty here) must not wipe the turn the admin just made.
    const turns = result.current.agent.turns;
    expect(turns.map((t) => t.userText)).toEqual(["in flight"]);
    expect(turns[0].status).toBe("error");
    expect(turns[0].errorDetail).toBe(
      "Connection lost before the answer arrived. Reload the page to see what was saved."
    );
    expect(result.current.agent.isStreaming).toBe(false);

    const ws2 = FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
    act(() => ws2.simulateOpen());
    await waitFor(() => expect(result.current.agent.ready).toBe(true));
    let accepted = false;
    act(() => {
      accepted = result.current.agent.send("again", {});
    });
    expect(accepted).toBe(true);
  });
});

describe("useAdminAgent connection state", () => {
  it("is connecting, then open, and lost after a close that never reconnects (4001)", async () => {
    const { result } = renderHook(() => useAdminAgent(), { wrapper });
    const ws = await waitForAuthenticatedSocket();
    expect(result.current.connection).toBe("connecting");
    act(() => ws.simulateOpen());
    expect(result.current.connection).toBe("open");
    act(() => {
      ws.readyState = FakeWebSocket.CLOSED;
      ws.onclose?.({ code: 4001 });
    });
    expect(result.current.connection).toBe("lost");
    expect(result.current.ready).toBe(false);
  });

  it("goes back to connecting on a transport drop and is lost once the retries are used up", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { result } = renderHook(() => useAdminAgent(), { wrapper });
      let ws = await waitForAuthenticatedSocket();
      act(() => ws.simulateOpen());
      // Five retries are allowed; each drop before the socket opens uses one.
      for (let i = 0; i < 5; i++) {
        act(() => {
          ws.readyState = FakeWebSocket.CLOSED;
          ws.onclose?.({ code: 1006 });
        });
        expect(result.current.connection).toBe("connecting");
        await act(async () => {
          await vi.advanceTimersByTimeAsync(20000);
        });
        ws = FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
      }
      act(() => {
        ws.readyState = FakeWebSocket.CLOSED;
        ws.onclose?.({ code: 1006 });
      });
      expect(result.current.connection).toBe("lost");
    } finally {
      vi.useRealTimers();
    }
  });

  it("ends a streaming turn as an error when the socket closes", async () => {
    const { result } = renderHook(() => useAdminAgent(), { wrapper });
    const ws = await waitForAuthenticatedSocket();
    act(() => ws.simulateOpen());
    await waitFor(() => expect(result.current.ready).toBe(true));
    act(() => {
      result.current.send("hello", {});
    });
    ws.simulateMessage({
      type: "confirm_request",
      request_id: "r1",
      tool: "create_automation_block",
      arguments: {},
    });
    await waitFor(() => expect(result.current.turns[0].pendingConfirm).toBeDefined());
    act(() => {
      ws.readyState = FakeWebSocket.CLOSED;
      ws.onclose?.({ code: 1006 });
    });
    expect(result.current.isStreaming).toBe(false);
    expect(result.current.turns[0].status).toBe("error");
    expect(result.current.turns[0].pendingConfirm).toBeUndefined();
  });
});

describe("useAdminAgent reset during the first history load", () => {
  it("does not bring the cleared conversation back when the load lands after a reset", async () => {
    let resolveHistory: (r: Response) => void = () => {};
    fetchStub.mockReturnValueOnce(new Promise<Response>((res) => (resolveHistory = res)));
    const { result } = renderHook(() => useAdminAgent(), { wrapper });
    await waitForAuthenticatedSocket();
    fetchStub.mockImplementation(async () => new Response(null, { status: 204 }));
    await act(async () => {
      await result.current.reset();
    });
    await act(async () => {
      resolveHistory(
        jsonResponse({
          id: "c",
          created_at: "2026-01-01T00:00:00Z",
          messages: [
            {
              id: "m1",
              sequence: 1,
              role: "user",
              content: "old",
              agent_actions: null,
              draft_data: null,
              trace_events: null,
              files: [],
              created_at: "2026-01-01T00:00:00Z",
            },
          ],
        })
      );
    });
    expect(result.current.turns).toEqual([]);
  });
});
