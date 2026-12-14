/**
 * Sociable tests for useChatEngine's `consult_persona` handoff handling
 * (the consult_persona handoff).
 *
 * Verifies the real hook, driven only through faked `WebSocket`/`fetch`
 * seams (same harness shape as useChatEngine.personaSelection.test.tsx):
 *   1. A "started" `consult` frame creates `turn.consult`, snapshotting
 *      `responseText.length` as `splitAt`.
 *   2. A terminal `consult` frame updates `turn.consult` in place rather
 *      than replacing it wholesale.
 *   3. A SECOND, refused consult (the handoff limit) — to a DIFFERENT
 *      persona — never overwrites the first, completed marker.
 *   4. A guard-refused consult (a terminal frame with NO preceding
 *      "started") never creates a `turn.consult` at all — no divider for a
 *      handoff that never started.
 *   5. I6: `turn.persona` (driven solely by the dedicated `routed` frame —
 *      which fires
 *      once, before any consult) is never touched by a `consult` frame of
 *      any status.
 *   6. `Turn.consult` is built from the dedicated `consult` frame — NOT
 *      from a `persona_consulted` `trace_event` frame, which is gated by
 *      detailed-view mode and merely
 *      appended to `traceEvents` for `TracePanel`'s own, still-gated,
 *      trace line.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "./adapter";
import { PlatformAdapterProvider } from "./adapter";
import { useChatEngine } from "./useChatEngine";

// ---------------------------------------------------------------------------
// Fake WebSocket (identical shape to useChatEngine.personaSelection.test.tsx)
// ---------------------------------------------------------------------------

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;

  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;

  readonly url: string;
  readonly sentFrames: Record<string, unknown>[] = [];

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.lastInstance = this;
  }

  send(data: string) {
    try {
      this.sentFrames.push(JSON.parse(data));
    } catch {
      // ignore malformed
    }
  }

  close() {}

  triggerOpen() {
    this.onopen?.(new Event("open"));
  }

  triggerFrame(frame: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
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

  const ws = FakeWebSocket.lastInstance as FakeWebSocket;
  return { result, ws };
}

/** Sends a turn and returns once it's the one live "pending" turn — mirrors
 * how a `trace_event`/`consult` frame's `targetId` resolution needs a real
 * in-flight turn to attach to (`currentTurnIdRef`/`lastTurnIdRef` in
 * useChatEngine.ts). */
async function sendTurn(
  result: ReturnType<typeof renderHook<ReturnType<typeof useChatEngine>, unknown>>["result"],
  ws: FakeWebSocket
) {
  await act(async () => {
    result.current.setInputText("what's the Meridian status?");
  });
  await act(async () => {
    result.current.handleSend();
  });
  await waitFor(() => expect(ws.sentFrames.length).toBeGreaterThan(0));
  await waitFor(() => expect(result.current.turns).toHaveLength(1));
}

type ConsultStatus = "started" | "success" | "rbac_denied" | "error" | "limit";

/** The dedicated `consult` frame — what
 * actually drives `Turn.consult`. Sent unconditionally by the backend,
 * regardless of detailed-view mode. */
async function sendConsultFrame(
  ws: FakeWebSocket,
  personaName: string,
  personaId: string,
  status: ConsultStatus,
  toolCalls = 0,
  skillId = `${personaId}-skill`
) {
  await act(async () => {
    ws.triggerFrame({
      type: "consult",
      target_persona_id: personaId,
      target_persona_name: personaName,
      target_skill_id: skillId,
      status,
      tool_calls: toolCalls,
    });
  });
}

/** The dedicated `routed` frame — what
 * actually drives `Turn.persona` now. Sent unconditionally by the backend,
 * regardless of detailed-view mode, once per turn before any consult. */
async function sendRoutedFrame(
  ws: FakeWebSocket,
  personaName: string,
  personaId: string,
  iconUrl: string | null = null
) {
  await act(async () => {
    ws.triggerFrame({
      type: "routed",
      persona_id: personaId,
      persona_name: personaName,
      persona_icon_url: iconUrl,
    });
  });
}

/** The `persona_consulted` `trace_event` twin of the same event — gated by
 * detailed-view mode in production, and only ever pushed into
 * `traceEvents` (for `TracePanel`) by the reducer, never used to build
 * `Turn.consult`. */
async function sendConsultTraceEvent(
  ws: FakeWebSocket,
  sequence: number,
  personaName: string,
  personaId: string,
  status: ConsultStatus,
  toolCalls = 0
) {
  await act(async () => {
    ws.triggerFrame({
      type: "trace_event",
      event_type: "persona_consulted",
      sequence,
      actor: "subagent",
      payload: {
        target_persona_id: personaId,
        target_persona_name: personaName,
        target_skill_id: `${personaId}-skill`,
        status,
        tool_calls: toolCalls,
      },
    });
  });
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

describe("useChatEngine — consult_persona handoff handling", () => {
  it("a 'started' consult frame creates turn.consult, snapshotting the current responseText length as splitAt", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await sendTurn(result, ws);

    await sendRoutedFrame(ws, "Sales Ops", "persona-a");
    await waitFor(() => expect(result.current.turns[0]?.persona?.name).toBe("Sales Ops"));

    // Some text streams in before the handoff (the general/theoretical case
    // — see ConsultMarker.splitAt's docstring for why this is rare today).
    await act(async () => {
      ws.triggerFrame({ type: "text_chunk", turn_id: undefined, content: "let me check — " });
    });
    await waitFor(() => expect(result.current.turns[0]?.responseText).toBe("let me check — "));

    await sendConsultFrame(ws, "Finance", "persona-b", "started");

    await waitFor(() => expect(result.current.turns[0]?.consult).toBeDefined());
    expect(result.current.turns[0]?.consult).toEqual({
      personaName: "Finance",
      personaId: "persona-b",
      skillId: "persona-b-skill",
      status: "started",
      toolCalls: 0,
      splitAt: "let me check — ".length,
    });
  });

  it("a terminal consult frame updates the existing marker in place rather than replacing it wholesale", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await sendTurn(result, ws);

    await sendConsultFrame(ws, "Finance", "persona-b", "started");
    await waitFor(() => expect(result.current.turns[0]?.consult?.status).toBe("started"));

    await sendConsultFrame(ws, "Finance", "persona-b", "success", 2);

    await waitFor(() => expect(result.current.turns[0]?.consult?.status).toBe("success"));
    expect(result.current.turns[0]?.consult).toEqual({
      personaName: "Finance",
      personaId: "persona-b",
      skillId: "persona-b-skill",
      status: "success",
      toolCalls: 2,
      splitAt: 0,
    });
  });

  it("a SECOND, refused consult (the handoff limit) never overwrites the first, completed marker", async () => {
    // The real event sequence the handoff-limit produces (see
    // `backend/tests/integration/test_persona_consult.py::test_consult_second_attempt_in_one_turn_refused`
    // and `_check_consult_guards` in `backend/agents/groups/base.py`):
    // a first consult starts and completes successfully, then a SECOND
    // consult attempt — to a DIFFERENT persona — is refused by
    // `MAX_HANDOFFS_PER_TURN` and writes only a "limit" terminal event
    // (no preceding "started" for ITS OWN target). Before the fix, the
    // reducer applied ANY terminal event to whatever marker already
    // existed, so this "limit" event (targeting Legal) silently
    // overwrote the completed Finance marker.
    const { result, ws } = await bootHook(makeAdapter());
    await sendTurn(result, ws);

    await sendConsultFrame(ws, "Finance", "persona-b", "started");
    await waitFor(() => expect(result.current.turns[0]?.consult?.status).toBe("started"));

    await sendConsultFrame(ws, "Finance", "persona-b", "success", 2);
    await waitFor(() => expect(result.current.turns[0]?.consult?.status).toBe("success"));

    // The refused SECOND attempt, to a different persona + skill entirely —
    // also mirrored as its trace_event twin (detailed view on), exactly as
    // production sends both frames together.
    await sendConsultTraceEvent(ws, 1, "Finance", "persona-b", "started");
    await sendConsultTraceEvent(ws, 2, "Finance", "persona-b", "success", 2);
    await sendConsultFrame(ws, "Legal", "persona-c", "limit");
    await sendConsultTraceEvent(ws, 3, "Legal", "persona-c", "limit");

    // The trace event itself is still recorded (for TracePanel)...
    await waitFor(() =>
      expect(
        result.current.turns[0]?.traceEvents.filter((e) => e.event_type === "persona_consulted")
      ).toHaveLength(3)
    );
    // ...but the marker MUST still read the completed first consult, not
    // the refused second one.
    expect(result.current.turns[0]?.consult).toEqual({
      personaName: "Finance",
      personaId: "persona-b",
      skillId: "persona-b-skill",
      status: "success",
      toolCalls: 2,
      splitAt: 0,
    });
  });

  it("a SECOND, refused consult to the SAME persona + skill never overwrites the first, completed marker", async () => {
    // `applyConsultEvent`'s terminal-event
    // branch has TWO conjuncts (the target match — `personaId`/`skillId`,
    // AND `marker.status === "started"`) — the test above
    // only exercises the target conjunct (Legal vs Finance already differ), so a mutant that
    // dropped the `status === "started"` conjunct still passed it. The
    // backend's own pinned sequence
    // (`test_consult_second_attempt_in_one_turn_refused`) is the SAME
    // persona + skill twice: `started(Finance) → success(Finance, 2) →
    // limit(Finance)` — only the status conjunct (the marker is no longer
    // "started" once it's terminal) prevents the "limit" event from
    // clobbering the completed marker back down.
    const { result, ws } = await bootHook(makeAdapter());
    await sendTurn(result, ws);

    await sendConsultFrame(ws, "Finance", "persona-b", "started");
    await waitFor(() => expect(result.current.turns[0]?.consult?.status).toBe("started"));

    await sendConsultFrame(ws, "Finance", "persona-b", "success", 2);
    await waitFor(() => expect(result.current.turns[0]?.consult?.status).toBe("success"));

    // The refused SECOND attempt — same persona, same skill, no toolCalls
    // reported (a "limit" refusal never actually dispatched). There is
    // nothing to `waitFor` here (a no-op reducer application produces no
    // observable state transition), so assert directly.
    await sendConsultFrame(ws, "Finance", "persona-b", "limit");

    expect(result.current.turns[0]?.consult).toEqual({
      personaName: "Finance",
      personaId: "persona-b",
      skillId: "persona-b-skill",
      status: "success",
      toolCalls: 2,
      splitAt: 0,
    });
  });

  it("a guard-refused consult (terminal-only, no preceding 'started') never creates turn.consult", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await sendTurn(result, ws);

    await sendConsultFrame(ws, "Finance", "persona-b", "rbac_denied");
    await sendConsultTraceEvent(ws, 1, "Finance", "persona-b", "rbac_denied");

    // The trace event itself is still recorded (for TracePanel) — only the
    // divider marker is withheld.
    await waitFor(() =>
      expect(
        result.current.turns[0]?.traceEvents.some((e) => e.event_type === "persona_consulted")
      ).toBe(true)
    );
    expect(result.current.turns[0]?.consult).toBeUndefined();
  });

  it("a terminal consult frame for the same persona but a DIFFERENT skill never completes a started marker (matching keys on persona + skill)", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await sendTurn(result, ws);

    await sendConsultFrame(ws, "Finance", "persona-b", "started", 0, "skill-x");
    await waitFor(() => expect(result.current.turns[0]?.consult?.status).toBe("started"));

    await sendConsultFrame(ws, "Finance", "persona-b", "success", 3, "skill-y");
    expect(result.current.turns[0]?.consult).toEqual({
      personaName: "Finance",
      personaId: "persona-b",
      skillId: "skill-x",
      status: "started",
      toolCalls: 0,
      splitAt: 0,
    });

    await sendConsultFrame(ws, "Finance", "persona-b", "success", 3, "skill-x");
    await waitFor(() => expect(result.current.turns[0]?.consult?.status).toBe("success"));
    expect(result.current.turns[0]?.consult?.toolCalls).toBe(3);
  });

  it("the routed frame drives turn.persona directly from its persona_name/persona_icon_url", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await sendTurn(result, ws);

    await sendRoutedFrame(ws, "Sales Ops", "persona-a", "https://cdn.example.com/sales.png");

    await waitFor(() =>
      expect(result.current.turns[0]?.persona).toEqual({
        name: "Sales Ops",
        iconUrl: "https://cdn.example.com/sales.png",
        description: null,
      })
    );
  });

  it("I6: turn.persona (from the routed frame) is never touched by a consult frame, of any status", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await sendTurn(result, ws);

    await sendRoutedFrame(ws, "Sales Ops", "persona-a");
    await waitFor(() => expect(result.current.turns[0]?.persona?.name).toBe("Sales Ops"));

    await sendConsultFrame(ws, "Finance", "persona-b", "started");
    await sendConsultFrame(ws, "Finance", "persona-b", "success", 1);

    await waitFor(() => expect(result.current.turns[0]?.consult?.status).toBe("success"));
    // Still "Sales Ops" — never overwritten with "Finance".
    expect(result.current.turns[0]?.persona?.name).toBe("Sales Ops");
  });

  it("a persona_consulted trace_event ALONE (no consult frame — e.g. a client that somehow only received the gated frame) never builds turn.consult", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await sendTurn(result, ws);

    await sendConsultTraceEvent(ws, 1, "Finance", "persona-b", "started");
    await sendConsultTraceEvent(ws, 2, "Finance", "persona-b", "success", 2);

    await waitFor(() =>
      expect(
        result.current.turns[0]?.traceEvents.filter((e) => e.event_type === "persona_consulted")
      ).toHaveLength(2)
    );
    // No dedicated `consult` frame ever arrived, so no marker — the divider
    // is driven exclusively by the `consult` frame, never by `trace_event`.
    expect(result.current.turns[0]?.consult).toBeUndefined();
  });

  it("a group_routed trace_event ALONE (no routed frame) never sets turn.persona", async () => {
    const { result, ws } = await bootHook(makeAdapter());
    await sendTurn(result, ws);

    await act(async () => {
      ws.triggerFrame({
        type: "trace_event",
        event_type: "group_routed",
        sequence: 1,
        actor: "supervisor",
        payload: {
          persona_id: "persona-a",
          persona_name: "Sales Ops",
          persona_icon_url: null,
          skill_id: "persona-a-skill",
        },
      });
    });

    await waitFor(() =>
      expect(
        result.current.turns[0]?.traceEvents.some((e) => e.event_type === "group_routed")
      ).toBe(true)
    );
    // No dedicated `routed` frame ever arrived, so no pill — the pill is
    // driven exclusively by the `routed` frame, never by `trace_event`.
    expect(result.current.turns[0]?.persona).toBeNull();
  });
});
