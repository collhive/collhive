/**
 * Sociable tests for useChatEngine.hydrateTurns — rebuilding `Turn.consult`
 * from persisted `persona_consulted` trace events on reload.
 *
 * Before this fix, `hydrateTurns` always set `consult: undefined` — a
 * conversation reload lost the consult_persona handoff divider even though the exact
 * same trace events that build it live (`useChatEngine.consultPersona.test.tsx`)
 * come back unconditionally on every `GET /api/conversations/{id}`
 * response, regardless of detailed-view mode.
 *
 * Uses the same harness as useChatEngine.hydrateTurns.test.tsx (real hook,
 * real PlatformAdapter, FakeWebSocket, faked fetch). `hydrateTurns` is
 * called directly on `result.current`.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { useChatEngine } from "./useChatEngine";

// ---------------------------------------------------------------------------
// Fake WebSocket (identical to useChatEngine.hydrateTurns.test.tsx)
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

describe("useChatEngine.hydrateTurns — rebuilding Turn.consult on reload", () => {
  it("a started + success pair of persisted trace events rebuilds the marker", async () => {
    const { result } = await bootHook(makeAdapter());

    await act(async () => {
      result.current.hydrateTurns([
        {
          id: "msg-1",
          sequence: 1,
          role: "user",
          content: "Where do we stand on the Meridian renewal?",
          created_at: "2025-01-01T00:00:00Z",
          images: [],
        },
        {
          id: "msg-2",
          sequence: 2,
          role: "assistant",
          content: "I checked with Finance — the balance is outstanding.",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
          trace_events: [
            {
              event_type: "persona_consulted",
              sequence: 1,
              actor: "subagent",
              ts: "2025-01-01T00:00:01Z",
              payload: {
                target_persona_id: "persona-b",
                target_persona_name: "Finance",
                target_skill_id: "persona-b-skill",
                status: "started",
                tool_calls: 0,
              },
            },
            {
              event_type: "persona_consulted",
              sequence: 2,
              actor: "subagent",
              ts: "2025-01-01T00:00:02Z",
              payload: {
                target_persona_id: "persona-b",
                target_persona_name: "Finance",
                target_skill_id: "persona-b-skill",
                status: "success",
                tool_calls: 2,
              },
            },
          ],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    expect(result.current.turns[0]?.consult).toEqual({
      personaName: "Finance",
      personaId: "persona-b",
      skillId: "persona-b-skill",
      status: "success",
      toolCalls: 2,
      splitAt: 0,
    });
  });

  it("a guard-refused consult (terminal-only, no preceding 'started') rebuilds no marker", async () => {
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
          content: "I can't help with that part.",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
          trace_events: [
            {
              event_type: "persona_consulted",
              sequence: 1,
              actor: "subagent",
              ts: "2025-01-01T00:00:01Z",
              payload: {
                target_persona_id: "persona-b",
                target_persona_name: "Finance",
                target_skill_id: "persona-b-skill",
                status: "rbac_denied",
                tool_calls: 0,
              },
            },
          ],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    expect(result.current.turns[0]?.consult).toBeUndefined();
    // Still recorded for TracePanel.
    expect(
      result.current.turns[0]?.traceEvents.some((e) => e.event_type === "persona_consulted")
    ).toBe(true);
  });

  it("a SECOND, refused consult (the handoff limit) never overwrites the first, completed marker on reload — mirrors the live fix", async () => {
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
          content: "Here's what I found.",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
          trace_events: [
            {
              event_type: "persona_consulted",
              sequence: 1,
              actor: "subagent",
              ts: "2025-01-01T00:00:01Z",
              payload: {
                target_persona_id: "persona-b",
                target_persona_name: "Finance",
                target_skill_id: "persona-b-skill",
                status: "started",
                tool_calls: 0,
              },
            },
            {
              event_type: "persona_consulted",
              sequence: 2,
              actor: "subagent",
              ts: "2025-01-01T00:00:02Z",
              payload: {
                target_persona_id: "persona-b",
                target_persona_name: "Finance",
                target_skill_id: "persona-b-skill",
                status: "success",
                tool_calls: 2,
              },
            },
            {
              event_type: "persona_consulted",
              sequence: 3,
              actor: "subagent",
              ts: "2025-01-01T00:00:03Z",
              payload: {
                target_persona_id: "persona-c",
                target_persona_name: "Legal",
                target_skill_id: "persona-c-skill",
                status: "limit",
                tool_calls: 0,
              },
            },
          ],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    expect(result.current.turns[0]?.consult).toEqual({
      personaName: "Finance",
      personaId: "persona-b",
      skillId: "persona-b-skill",
      status: "success",
      toolCalls: 2,
      splitAt: 0,
    });
  });

  it("a SECOND, refused consult to the SAME persona + skill never overwrites the first, completed marker on reload", async () => {
    // Mirrors the live test "a SECOND, refused consult to the SAME persona + skill never overwrites the first, completed marker" in useChatEngine.consultPersona.test.tsx —
    // the backend's own pinned sequence
    // (`test_consult_second_attempt_in_one_turn_refused`) is the SAME
    // persona + skill twice, not a different one (the existing test above
    // uses Legal/persona-c, which the target conjunct alone already
    // rejects). Only the `status === "started"` conjunct in
    // `applyConsultEvent` prevents this "limit" event from clobbering the
    // already-completed marker back down.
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
          content: "Here's what I found.",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
          trace_events: [
            {
              event_type: "persona_consulted",
              sequence: 1,
              actor: "subagent",
              ts: "2025-01-01T00:00:01Z",
              payload: {
                target_persona_id: "persona-b",
                target_persona_name: "Finance",
                target_skill_id: "persona-b-skill",
                status: "started",
                tool_calls: 0,
              },
            },
            {
              event_type: "persona_consulted",
              sequence: 2,
              actor: "subagent",
              ts: "2025-01-01T00:00:02Z",
              payload: {
                target_persona_id: "persona-b",
                target_persona_name: "Finance",
                target_skill_id: "persona-b-skill",
                status: "success",
                tool_calls: 2,
              },
            },
            {
              event_type: "persona_consulted",
              sequence: 3,
              actor: "subagent",
              ts: "2025-01-01T00:00:03Z",
              payload: {
                target_persona_id: "persona-b",
                target_persona_name: "Finance",
                target_skill_id: "persona-b-skill",
                status: "limit",
                tool_calls: 0,
              },
            },
          ],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    expect(result.current.turns[0]?.consult).toEqual({
      personaName: "Finance",
      personaId: "persona-b",
      skillId: "persona-b-skill",
      status: "success",
      toolCalls: 2,
      splitAt: 0,
    });
  });

  it("no persona_consulted trace events → no marker (the ordinary, non-handoff turn)", async () => {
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
          content: "Sure, here's your calendar for today.",
          created_at: "2025-01-01T00:00:01Z",
          images: [],
          trace_events: [],
        },
      ]);
    });

    await waitFor(() => expect(result.current.turns).toHaveLength(1));
    expect(result.current.turns[0]?.consult).toBeUndefined();
  });
});
