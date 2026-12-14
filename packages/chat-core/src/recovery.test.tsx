/**
 * The bubble's recovery line (`recoveryNote`) and the clock
 * that ticks it (`useCountdown`), shared by web, desktop and mobile.
 */
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { recoveryNote } from "./recovery";
import type { Turn } from "./types";
import { useCountdown } from "./useCountdown";

function turn(over: Partial<Turn>): Turn {
  return {
    id: "t1",
    userText: "hi",
    traceEvents: [],
    responseText: "",
    errorDetail: null,
    status: "pending",
    persona: null,
    consentState: null,
    credentialState: null,
    ...over,
  };
}

const wait = { attempt: 2, maxAttempts: 3, waitMs: 80_000, deadline: 1_080_000 };
const off = (remainingMs: number) => ({ detailsShown: false, remainingMs });
const on = (remainingMs: number) => ({ detailsShown: true, remainingMs });

describe("recoveryNote — details off", () => {
  it("counts down, and announces the wait as the frame gave it", () => {
    const t = turn({ recovery: "retrying", retryWait: wait });
    expect(recoveryNote(t, off(80_000))).toEqual({
      text: "Model busy — retrying in 1 min 20 s",
      announce: "Model busy — retrying in 1 min 20 s (attempt 2 of 3)",
      live: true,
    });
    // A tick changes the text, never what is announced.
    expect(recoveryNote(t, off(44_200))).toEqual({
      text: "Model busy — retrying in 45 s",
      announce: "Model busy — retrying in 1 min 20 s (attempt 2 of 3)",
      live: true,
    });
  });

  it("reads 'retrying…' once the wait is over", () => {
    const t = turn({ recovery: "retrying", retryWait: wait });
    expect(recoveryNote(t, off(0))?.text).toBe("Model busy — retrying…");
  });

  it("never names the model, even when the frame carried one", () => {
    const t = turn({
      recovery: "retrying",
      retryWait: { ...wait, modelName: "Claude Sonnet" },
      recoveryModel: "Mistral Large",
    });
    expect(JSON.stringify(recoveryNote(t, off(17_000)))).not.toMatch(/Claude|Mistral/);
    expect(
      recoveryNote(turn({ recovery: "fallback", recoveryModel: "Mistral Large" }), off(0))?.text
    ).toBe("Switched to the backup model");
  });

  it("keeps the original copy without a wait, and the after-turn notes", () => {
    expect(recoveryNote(turn({ recovery: "retrying" }), off(0))?.text).toBe(
      "Model busy — retrying…"
    );
    expect(
      recoveryNote(turn({ recovery: "retrying", status: "done", retryWait: wait }), off(9_000))
    ).toEqual({
      text: "Model was busy — retried",
      announce: "Model was busy — retried",
      live: false,
    });
    expect(recoveryNote(turn({ recovery: "fallback", status: "done" }), off(0))?.text).toBe(
      "Switched to the backup model"
    );
    expect(recoveryNote(turn({}), off(0))).toBeNull();
  });
});

describe("recoveryNote — details shown", () => {
  const row = {
    type: "trace_event" as const,
    event_type: "llm_retrying",
    sequence: 4,
    actor: "subagent",
    payload: {
      model_name: "claude-sonnet-4-6",
      model_display_name: "Claude Sonnet",
      status_code: 429,
      error_kind: null,
      attempt: 2,
      max_attempts: 3,
      wait_ms: 17_000,
      retry_after_ms: 17_000,
      wait_source: "retry_after",
      rate_limit: { remaining: { "x-ratelimit-remaining-requests": "0" } },
    },
  };
  const w = {
    attempt: 2,
    maxAttempts: 3,
    waitMs: 17_000,
    deadline: 17_000,
    modelName: "Claude Sonnet",
  };

  it("names the model and the numbers from the trace row, with the time left", () => {
    const t = turn({ recovery: "retrying", retryWait: w, traceEvents: [row] });
    expect(recoveryNote(t, on(12_000))).toEqual({
      text: "Retrying Claude Sonnet (rate limited, 429) — attempt 2 of 3, waiting 17 s (Retry-After) — retrying in 12 s",
      // What is announced comes from the frame alone.
      announce: "Retrying Claude Sonnet — attempt 2 of 3, waiting 17 s",
      live: true,
    });
    expect(recoveryNote(t, on(0))?.text).toBe(
      "Retrying Claude Sonnet (rate limited, 429) — attempt 2 of 3, waiting 17 s (Retry-After)"
    );
  });

  it("a wait set by an exhausted quota reads (quota resets), not (backoff)", () => {
    const quota = {
      ...row,
      payload: { ...row.payload, wait_ms: 30_000, wait_source: "rate_limit_reset" },
    };
    const t = turn({
      recovery: "retrying",
      retryWait: { ...w, waitMs: 30_000, deadline: 30_000 },
      traceEvents: [quota],
    });
    expect(recoveryNote(t, on(0))?.text).toBe(
      "Retrying Claude Sonnet (rate limited, 429) — attempt 2 of 3, waiting 30 s (quota resets)"
    );
    const backoff = {
      ...row,
      payload: { ...row.payload, wait_ms: 30_000, wait_source: "exponential_jitter" },
    };
    expect(
      recoveryNote(
        turn({
          recovery: "retrying",
          retryWait: { ...w, waitMs: 30_000, deadline: 30_000 },
          traceEvents: [backoff],
        }),
        on(0)
      )?.text
    ).toContain("waiting 30 s (backoff)");
  });

  it("before this retry's row arrives, says what the frame said — no guessed reason", () => {
    const stale = { ...row, payload: { ...row.payload, attempt: 1, wait_ms: 3_000 } };
    const t = turn({ recovery: "retrying", retryWait: w, traceEvents: [stale] });
    expect(recoveryNote(t, on(17_000))?.announce).toBe(
      "Retrying Claude Sonnet — attempt 2 of 3, waiting 17 s"
    );
  });

  it("names the backup on a switch", () => {
    expect(
      recoveryNote(turn({ recovery: "fallback", recoveryModel: "Mistral Large" }), on(0))?.text
    ).toBe("Switched to the backup model (Mistral Large)");
  });
});

describe("recoveryNote", () => {
  const row = {
    type: "trace_event" as const,
    event_type: "llm_retrying",
    sequence: 4,
    actor: "subagent",
    payload: {
      model_name: "claude-sonnet-4-6",
      model_display_name: "Claude Sonnet",
      status_code: 429,
      attempt: 2,
      max_attempts: 3,
      wait_ms: 17_000,
      wait_source: "retry_after",
    },
  };
  const w = {
    attempt: 2,
    maxAttempts: 3,
    waitMs: 17_000,
    deadline: 17_000,
    modelName: "Claude Sonnet",
  };

  it("once the answer starts, the facts stay and the announced text does not change", () => {
    for (const detailsShown of [false, true]) {
      const before = recoveryNote(
        turn({ recovery: "retrying", retryWait: w, traceEvents: [row] }),
        {
          detailsShown,
          remainingMs: 9_000,
        }
      );
      const after = recoveryNote(
        turn({
          recovery: "retrying",
          retryWait: { ...w, ended: true },
          traceEvents: [row],
          responseText: "Here",
        }),
        { detailsShown, remainingMs: 9_000 }
      );
      expect(after?.announce).toBe(before?.announce);
      // No countdown once the answer has started.
      expect(after?.text).not.toMatch(/retrying in/);
    }
    expect(
      recoveryNote(
        turn({ recovery: "retrying", retryWait: { ...w, ended: true }, traceEvents: [row] }),
        on(9_000)
      )?.text
    ).toBe(
      "Retrying Claude Sonnet (rate limited, 429) — attempt 2 of 3, waiting 17 s (Retry-After)"
    );
  });

  it("m1: the trace row arriving after the frame changes the visible line, not the announced one", () => {
    const frameOnly = recoveryNote(turn({ recovery: "retrying", retryWait: w }), on(17_000));
    const withRow = recoveryNote(
      turn({ recovery: "retrying", retryWait: w, traceEvents: [row] }),
      on(17_000)
    );
    expect(frameOnly?.announce).toBe("Retrying Claude Sonnet — attempt 2 of 3, waiting 17 s");
    expect(withRow?.announce).toBe(frameOnly?.announce);
    expect(withRow?.text).not.toBe(frameOnly?.text);
  });

  it("m2: two retries with the same wait announce different text", () => {
    const fixed = { maxAttempts: 3, waitMs: 5_000, deadline: 5_000 };
    const first = recoveryNote(
      turn({ recovery: "retrying", retryWait: { ...fixed, attempt: 1 } }),
      off(5_000)
    );
    const second = recoveryNote(
      turn({ recovery: "retrying", retryWait: { ...fixed, attempt: 2 } }),
      off(5_000)
    );
    expect(first?.announce).toBe("Model busy — retrying in 5 s (attempt 1 of 3)");
    expect(second?.announce).toBe("Model busy — retrying in 5 s (attempt 2 of 3)");
    // The visible countdown stays short.
    expect(second?.text).toBe("Model busy — retrying in 5 s");
  });

  it("n3: details turned on mid-wait without a name show no placeholder", () => {
    const note = recoveryNote(
      turn({ recovery: "retrying", retryWait: { ...w, modelName: undefined } }),
      on(17_000)
    );
    expect(note?.announce).toBe("Retrying — attempt 2 of 3, waiting 17 s");
    expect(note?.text).not.toMatch(/\bmodel\b/);
  });
});

describe("useCountdown", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(0);
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("ticks once a second on the second boundary and stops at 0", () => {
    const { result } = renderHook(() => useCountdown(2_500));
    expect(result.current).toBe(2_500);
    act(() => {
      vi.advanceTimersByTime(500);
    });
    expect(result.current).toBe(2_000);
    act(() => {
      vi.advanceTimersByTime(1_000);
    });
    expect(result.current).toBe(1_000);
    act(() => {
      vi.advanceTimersByTime(1_000);
    });
    expect(result.current).toBe(0);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("is 0, with no timer, when no wait runs", () => {
    const { result } = renderHook(() => useCountdown(undefined));
    expect(result.current).toBe(0);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("follows a new deadline and drops the old timer", () => {
    const { result, rerender, unmount } = renderHook(({ d }) => useCountdown(d), {
      initialProps: { d: 5_000 as number | undefined },
    });
    rerender({ d: 60_000 });
    expect(result.current).toBe(60_000);
    expect(vi.getTimerCount()).toBe(1);
    unmount();
    expect(vi.getTimerCount()).toBe(0);
  });
});
