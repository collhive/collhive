/**
 * A reloaded turn running elsewhere, in the real MessageBubble
 * (LastSeenAliveLine, chat-core's `lastSeenAliveNote`, `useLastSeenAge` and
 * `formatDuration`) against hand-built `Turn` fixtures; only time is faked.
 * Which turn gets ↻ Retry end to end is ChatScreen.lastSeenAlive.test.tsx.
 */
import type { LastSeenAlive, Turn } from "@collhive/chat-core";
import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function turnFor(alive: LastSeenAlive): Turn {
  return {
    id: "history-3",
    userText: "Reconcile every invoice of October",
    traceEvents: [],
    responseText: "",
    errorDetail: alive.running ? null : "No answer was received for this message.",
    status: alive.running ? "done" : "error",
    persona: null,
    consentState: null,
    credentialState: null,
    userMessageId: "m-3",
    retryable: alive.running ? undefined : true,
    wroteTools: alive.running ? undefined : null,
    stillRunning: alive.running ? true : undefined,
    lastSeenAlive: alive,
  };
}

function bubble(turn: Turn, onRetry?: () => void) {
  return (
    <MessageBubble
      turn={turn}
      detailedView={false}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
      onRetry={onRetry}
    />
  );
}

const visible = () => screen.getByTestId("last-seen-alive-text").textContent;
const announced = () => screen.getByTestId("last-seen-alive-announce");
const tick = (ms: number) =>
  act(() => {
    vi.advanceTimersByTime(ms);
  });

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(0);
});

afterEach(() => {
  vi.useRealTimers();
});

describe("LastSeenAliveLine", () => {
  it("running: says so, and ticks the server's age on locally", () => {
    render(bubble(turnFor({ running: true, ageMs: 20_000, readAt: 0 })));
    expect(visible()).toBe("Still working on another device or tab — last seen alive 20 s ago");
    tick(5_000);
    expect(visible()).toBe("Still working on another device or tab — last seen alive 25 s ago");
    tick(60_000);
    expect(visible()).toBe(
      "Still working on another device or tab — last seen alive 1 min 25 s ago"
    );
    // The old line and the empty-turn fallback are gone.
    expect(screen.queryByText("Still working on this — reload to check.")).toBeNull();
    expect(screen.queryByText("No response.")).toBeNull();
  });

  it("stopped: says so in place of 'no answer'", () => {
    render(bubble(turnFor({ running: false, ageMs: 14 * 60_000, readAt: 0 }), vi.fn()));
    expect(visible()).toBe("This answer stopped — last seen alive 14 min ago");
    expect(screen.queryByText("No answer was received for this message.")).toBeNull();
  });

  it("flips to stopped by itself once the age passes the stale bound", () => {
    render(bubble(turnFor({ running: true, ageMs: 110_000, readAt: 0 })));
    expect(visible()).toBe(
      "Still working on another device or tab — last seen alive 1 min 50 s ago"
    );
    tick(10_000);
    expect(visible()).toBe("This answer stopped — last seen alive 2 min ago");
    expect(announced().textContent).toBe("This answer stopped");
  });

  it("the age counts from the read, whatever this device's clock says", () => {
    // Read at t=1 h by a clock an hour fast: only the time since counts.
    vi.setSystemTime(3_600_000);
    render(bubble(turnFor({ running: true, ageMs: 20_000, readAt: 3_600_000 })));
    expect(visible()).toBe("Still working on another device or tab — last seen alive 20 s ago");
  });
});

describe("LastSeenAliveLine — ↻ Retry", () => {
  it("is offered on a stopped answer", () => {
    render(bubble(turnFor({ running: false, ageMs: 125_000, readAt: 0 }), vi.fn()));
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
  });

  it("is hidden while it runs, even if a Retry handler is passed", () => {
    render(bubble(turnFor({ running: true, ageMs: 20_000, readAt: 0 }), vi.fn()));
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });
});

describe("LastSeenAliveLine — accessibility", () => {
  it("hides the ticking age; a polite region carries the state only", () => {
    render(bubble(turnFor({ running: true, ageMs: 20_000, readAt: 0 })));
    expect(screen.getByTestId("last-seen-alive-text").getAttribute("aria-hidden")).toBe("true");
    expect(screen.getByTestId("last-seen-alive").getAttribute("aria-live")).toBe("polite");
    expect(announced().textContent).toBe("Still working on another device or tab");
    tick(10_000);
    expect(announced().textContent).toBe("Still working on another device or tab");
  });

  it("announces once per change: a re-read leaves it alone, the flip to stopped changes it", () => {
    const { rerender } = render(bubble(turnFor({ running: true, ageMs: 20_000, readAt: 0 })));
    const node = announced();
    const seen: string[] = [];
    const observer = new MutationObserver(() => {});
    observer.observe(node, { childList: true, characterData: true, subtree: true });
    const record = () => {
      if (observer.takeRecords().length > 0) seen.push(node.textContent ?? "");
    };

    // A poll: still running, a fresher age.
    rerender(bubble(turnFor({ running: true, ageMs: 4_000, readAt: 30_000 })));
    tick(3_000);
    record();
    // Its process died: stopped.
    rerender(bubble(turnFor({ running: false, ageMs: 130_000, readAt: 60_000 }), vi.fn()));
    record();
    // Another poll, still stopped.
    rerender(bubble(turnFor({ running: false, ageMs: 160_000, readAt: 90_000 }), vi.fn()));
    tick(3_000);
    record();
    observer.disconnect();

    // The same node throughout (one stable tree), changed exactly once.
    expect(announced()).toBe(node);
    expect(seen).toEqual(["This answer stopped"]);
  });
});
