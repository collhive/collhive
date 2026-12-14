import type { MessageOut } from "@collhive/types";
import { describe, expect, it } from "vitest";
import { HEARTBEAT_STALE_MS, lastSeenAliveNote } from "./lastSeenAlive";
import { turnActivity } from "./turnActivity";
import type { LastSeenAlive, Turn } from "./types";
import { buildHydratedTurns } from "./useChatEngine";

function message(
  sequence: number,
  role: "user" | "assistant",
  content: string,
  retry: MessageOut["retry"] = null
): MessageOut {
  return {
    retry,
    id: `m-${sequence}`,
    sequence,
    role,
    content,
    created_at: "2026-10-06T10:00:00Z",
    trace_events: [],
    is_error: false,
    is_clarification: false,
    images: [],
    automation_run_id: null,
  } as MessageOut;
}

function turn(over: Partial<Turn> = {}): Turn {
  return {
    id: "t",
    userText: "hi",
    traceEvents: [],
    responseText: "",
    errorDetail: null,
    status: "pending",
    persona: null,
    consentState: null,
    credentialState: null,
    ...over,
  } as Turn;
}

describe("turnActivity - mirrors the server's _classify", () => {
  it("pending is busy, including waiting, regenerating, recovering and a Continue", () => {
    expect(turnActivity(turn())).toBe("busy");
    expect(turnActivity(turn({ waiting: "capacity" }))).toBe("busy");
    expect(turnActivity(turn({ regenerating: "same" }))).toBe("busy");
    expect(turnActivity(turn({ recovery: "retrying" }))).toBe("busy");
    expect(turnActivity(turn({ continuing: { base: "x" } }))).toBe("busy");
  });

  it("a paused turn, the tool-limit question, consent and credential need input", () => {
    expect(turnActivity(turn({ pausedFor: "desktop" }))).toBe("needs_input");
    expect(turnActivity(turn({ pausedFor: "tool_limit" }))).toBe("needs_input");
    expect(
      turnActivity(
        turn({ toolLimitPrompt: { requestId: "r", callsMade: 1, softLimit: 1, hardLimit: null } })
      )
    ).toBe("needs_input");
    expect(turnActivity(turn({ status: "needs_consent" }))).toBe("needs_input");
    expect(turnActivity(turn({ status: "needs_credential" }))).toBe("needs_input");
  });

  it("a turn running elsewhere (as hydration builds it: status done) is busy while fresh, failed once stale, on the line's own clock", () => {
    const hydrate = (retry: MessageOut["retry"]) =>
      buildHydratedTurns(
        [
          message(1, "user", "old question"),
          message(2, "assistant", "old answer"),
          message(3, "user", "long question", retry),
        ],
        1_000_000
      )[1];
    const running = hydrate({
      allowed: false,
      running: true,
      wrote_tools: null,
      heartbeat_age_ms: 5_000,
    });
    // The real hydration output: not "pending".
    expect(running).toMatchObject({ status: "done", stillRunning: true });
    expect(turnActivity(running, 5_000)).toBe("busy");
    // The age ticks on (the bubble's useLastSeenAge); the line and the dot flip together.
    expect(turnActivity(running, HEARTBEAT_STALE_MS - 1)).toBe("busy");
    expect(
      lastSeenAliveNote(running.lastSeenAlive as LastSeenAlive, HEARTBEAT_STALE_MS - 1).running
    ).toBe(true);
    expect(turnActivity(running, HEARTBEAT_STALE_MS)).toBe("failed");
    expect(
      lastSeenAliveNote(running.lastSeenAlive as LastSeenAlive, HEARTBEAT_STALE_MS).running
    ).toBe(false);
    // No heartbeat read: busy.
    const noBeat = hydrate({ allowed: false, running: true, wrote_tools: null });
    expect(noBeat).toMatchObject({ status: "done", stillRunning: true });
    expect(turnActivity(noBeat)).toBe("busy");
    // The server already says it is not running (a stopped attempt).
    const dead = hydrate({
      allowed: true,
      running: false,
      wrote_tools: null,
      heartbeat_age_ms: 5_000,
    });
    expect(turnActivity(dead)).toBe("failed");
  });

  it("done is ready; an answer the employee stopped is stopped", () => {
    expect(turnActivity(turn({ status: "done", responseText: "ok" }))).toBe("ready");
    expect(turnActivity(turn({ status: "done", cutOff: true, cutOffReason: "stopped" }))).toBe(
      "stopped"
    );
    expect(turnActivity(turn({ status: "done", cutOff: true, cutOffReason: "length" }))).toBe(
      "ready"
    );
  });

  it("error is failed, or stopped after the employee's Stop", () => {
    expect(turnActivity(turn({ status: "error", errorDetail: "x" }))).toBe("failed");
    expect(turnActivity(turn({ status: "error", stopped: true }))).toBe("stopped");
  });

  it("a declined consent is stopped", () => {
    expect(turnActivity(turn({ status: "consent_declined" }))).toBe("stopped");
  });
});
