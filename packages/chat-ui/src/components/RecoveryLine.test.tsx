/**
 * The bubble's retry countdown and its details-on line, in the
 * real MessageBubble (RecoveryLine, chat-core's `recoveryNote` and
 * `useCountdown`) against hand-built `Turn` fixtures; only time is faked.
 */
import type { Turn } from "@collhive/chat-core";
import type { TraceEventFrame } from "@collhive/types";
import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function pendingTurn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "Bill Meridian for October",
    traceEvents: [],
    responseText: "",
    errorDetail: null,
    status: "pending",
    persona: null,
    consentState: null,
    credentialState: null,
    recovery: "retrying",
    ...overrides,
  };
}

function renderBubble(turn: Turn, props: { detailedView?: boolean; debugView?: boolean } = {}) {
  return render(
    <MessageBubble
      turn={turn}
      detailedView={props.detailedView ?? false}
      debugView={props.debugView}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
    />
  );
}

const visible = () => screen.getByTestId("recovery-countdown").textContent;
const announced = () => screen.getByTestId("recovery-announce").textContent;
const tick = (ms: number) =>
  act(() => {
    vi.advanceTimersByTime(ms);
  });

// The frame arrived at t=0: `useChatEngine` fixed the deadline then.
const wait = (waitMs: number, over: Partial<NonNullable<Turn["retryWait"]>> = {}) => ({
  attempt: 2,
  maxAttempts: 3,
  waitMs,
  deadline: waitMs,
  ...over,
});

const retryRow: TraceEventFrame = {
  type: "trace_event",
  event_type: "llm_retrying",
  sequence: 3,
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
    rate_limit: {
      remaining: { "x-ratelimit-remaining-requests": "0" },
      reset: { "x-ratelimit-reset-requests": "12s" },
    },
  },
};

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(0);
});
afterEach(() => {
  vi.useRealTimers();
});

describe("RecoveryLine — the countdown, details off", () => {
  it("counts down once a second in minutes and seconds", () => {
    renderBubble(pendingTurn({ retryWait: wait(80_000) }));
    expect(visible()).toBe("Model busy — retrying in 1 min 20 s");
    tick(1_000);
    expect(visible()).toBe("Model busy — retrying in 1 min 19 s");
    tick(19_000);
    expect(visible()).toBe("Model busy — retrying in 1 min");
    tick(15_000);
    expect(visible()).toBe("Model busy — retrying in 45 s");
  });

  it("shows hours only from one hour", () => {
    renderBubble(pendingTurn({ retryWait: wait(3_720_000) }));
    expect(visible()).toBe("Model busy — retrying in 1 h 2 min");
  });

  it("reads 'retrying…' when the wait is over and nothing new has arrived", () => {
    renderBubble(pendingTurn({ retryWait: wait(2_000) }));
    expect(visible()).toBe("Model busy — retrying in 2 s");
    tick(1_000);
    expect(visible()).toBe("Model busy — retrying in 1 s");
    tick(1_000);
    expect(visible()).toBe("Model busy — retrying…");
    // And stops ticking.
    expect(vi.getTimerCount()).toBe(0);
  });

  it("never names the model with details off, even when the frame carried one", () => {
    renderBubble(
      pendingTurn({
        retryWait: wait(17_000, { modelName: "Claude Sonnet" }),
        traceEvents: [retryRow],
      })
    );
    expect(screen.getByTestId("recovery-line").textContent).not.toMatch(/Claude|429/);
  });

  it("a later frame restarts the countdown", () => {
    const { rerender } = renderBubble(pendingTurn({ retryWait: wait(5_000, { attempt: 1 }) }));
    tick(4_000);
    expect(visible()).toBe("Model busy — retrying in 1 s");
    rerender(
      <MessageBubble
        turn={pendingTurn({
          retryWait: { attempt: 2, maxAttempts: 3, waitMs: 30_000, deadline: 34_000 },
        })}
        detailedView={false}
        appDisplayName="Acme Assistant"
        popupCount={0}
        onInlineConnect={vi.fn()}
      />
    );
    expect(visible()).toBe("Model busy — retrying in 30 s");
    expect(announced()).toBe("Model busy — retrying in 30 s (attempt 2 of 3)");
  });

  it("a finished turn shows no countdown, only the quiet note", () => {
    renderBubble(pendingTurn({ status: "done", responseText: "Done.", retryWait: wait(60_000) }));
    expect(screen.getByTestId("recovery-line").textContent).toBe("Model was busy — retried");
    expect(screen.queryByTestId("recovery-countdown")).toBeNull();
    expect(vi.getTimerCount()).toBe(0);
  });
});

describe("RecoveryLine — accessibility", () => {
  it("hides the ticking text from assistive tech; the announced text holds still", () => {
    renderBubble(pendingTurn({ retryWait: wait(80_000) }));
    const line = screen.getByTestId("recovery-line");
    expect(line.getAttribute("aria-live")).toBe("polite");
    expect(screen.getByTestId("recovery-countdown").getAttribute("aria-hidden")).toBe("true");
    expect(announced()).toBe("Model busy — retrying in 1 min 20 s (attempt 2 of 3)");
    tick(30_000);
    expect(visible()).toBe("Model busy — retrying in 50 s");
    expect(announced()).toBe("Model busy — retrying in 1 min 20 s (attempt 2 of 3)");
    tick(60_000);
    expect(visible()).toBe("Model busy — retrying…");
    expect(announced()).toBe("Model busy — retrying in 1 min 20 s (attempt 2 of 3)");
  });
});

describe("RecoveryLine — details shown", () => {
  it("names the model and the numbers under Detailed view, with the time left", () => {
    renderBubble(
      pendingTurn({
        retryWait: wait(17_000, { modelName: "Claude Sonnet" }),
        traceEvents: [retryRow],
      }),
      { detailedView: true }
    );
    expect(visible()).toBe(
      "Retrying Claude Sonnet (rate limited, 429) — attempt 2 of 3, waiting 17 s (Retry-After) — retrying in 17 s"
    );
    // Announced from the frame alone.
    expect(announced()).toBe("Retrying Claude Sonnet — attempt 2 of 3, waiting 17 s");
    tick(17_000);
    expect(visible()).toBe(
      "Retrying Claude Sonnet (rate limited, 429) — attempt 2 of 3, waiting 17 s (Retry-After)"
    );
  });

  it("shows the in-stream error's kind in place of the status, under the debug view", () => {
    const row = {
      ...retryRow,
      payload: {
        ...retryRow.payload,
        status_code: 502,
        error_kind: "overloaded",
        wait_ms: 4_000,
        wait_source: "exponential_jitter",
      },
    };
    renderBubble(pendingTurn({ retryWait: wait(4_000), traceEvents: [row] }), { debugView: true });
    expect(visible()).toBe(
      "Retrying Claude Sonnet (overloaded) — attempt 2 of 3, waiting 4 s (backoff) — retrying in 4 s"
    );
  });

  it("keeps the bubble line free of the rate-limit headers (the trace line has them)", () => {
    renderBubble(pendingTurn({ retryWait: wait(17_000), traceEvents: [retryRow] }), {
      detailedView: true,
    });
    expect(visible()).not.toMatch(/remaining|resets/);
  });
});

describe("RecoveryLine", () => {
  const bubble = (t: Turn, detailedView = false) => (
    <MessageBubble
      turn={t}
      detailedView={detailedView}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
    />
  );

  it("the answer starting leaves the announced text unchanged", () => {
    const { rerender } = render(bubble(pendingTurn({ retryWait: wait(5_000) })));
    expect(announced()).toBe("Model busy — retrying in 5 s (attempt 2 of 3)");
    tick(5_000);
    // `useChatEngine` keeps the wait, marked ended, when the first text arrives.
    rerender(
      bubble(pendingTurn({ retryWait: { ...wait(5_000), ended: true }, responseText: "Here" }))
    );
    expect(announced()).toBe("Model busy — retrying in 5 s (attempt 2 of 3)");
    expect(visible()).toBe("Model busy — retrying…");
    expect(screen.getByTestId("recovery-countdown").getAttribute("aria-hidden")).toBe("true");
    expect(vi.getTimerCount()).toBe(0);
  });

  it("with details on, the facts stay once the answer starts", () => {
    const { rerender } = render(
      bubble(pendingTurn({ retryWait: wait(17_000), traceEvents: [retryRow] }), true)
    );
    const before = announced();
    rerender(
      bubble(
        pendingTurn({
          retryWait: { ...wait(17_000), ended: true },
          traceEvents: [retryRow],
          responseText: "Here",
        }),
        true
      )
    );
    expect(announced()).toBe(before);
    expect(visible()).toBe(
      "Retrying Claude Sonnet (rate limited, 429) — attempt 2 of 3, waiting 17 s (Retry-After)"
    );
  });

  it("m1: the live order — the frame, then its trace row — announces once", () => {
    const w = wait(17_000, { modelName: "Claude Sonnet" });
    const { rerender } = render(bubble(pendingTurn({ retryWait: w }), true));
    expect(visible()).toBe(
      "Retrying Claude Sonnet — attempt 2 of 3, waiting 17 s — retrying in 17 s"
    );
    const first = announced();
    rerender(bubble(pendingTurn({ retryWait: w, traceEvents: [retryRow] }), true));
    expect(visible()).toBe(
      "Retrying Claude Sonnet (rate limited, 429) — attempt 2 of 3, waiting 17 s (Retry-After) — retrying in 17 s"
    );
    expect(announced()).toBe(first);
  });

  it("n3: details on without a name show none", () => {
    render(bubble(pendingTurn({ retryWait: wait(17_000) }), true));
    expect(visible()).toBe("Retrying — attempt 2 of 3, waiting 17 s — retrying in 17 s");
  });
});
