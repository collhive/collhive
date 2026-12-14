/**
 * The compact bubble's running line and the turn's own activity
 * dot in the real MessageBubble. The line replaces the old static
 * "{app} is working…" under exactly its conditions (standard view, pending, no
 * waiting / paused / text / regeneration), has no live region, and is never
 * shown with Detailed view on. The dot shows in both views, on the turn that
 * is told it is the latest.
 */
import type { Turn } from "@collhive/chat-core";
import { buildHydratedTurns, HEARTBEAT_STALE_MS } from "@collhive/chat-core";
import type { MessageOut } from "@collhive/types";
import { act, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import MessageBubble from "./MessageBubble";

function message(sequence: number, role: "user" | "assistant", content: string): MessageOut {
  return {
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

function turn(overrides: Partial<Turn> = {}): Turn {
  return {
    id: "turn-1",
    userText: "what accounts do I have?",
    traceEvents: [],
    responseText: "",
    errorDetail: null,
    status: "pending",
    persona: null,
    consentState: null,
    credentialState: null,
    ...overrides,
  };
}

function bubble(t: Turn, extra: { detailedView?: boolean; showActivity?: boolean } = {}) {
  return (
    <MessageBubble
      turn={t}
      detailedView={extra.detailedView ?? false}
      appDisplayName="Acme Assistant"
      popupCount={0}
      onInlineConnect={vi.fn()}
      showActivity={extra.showActivity}
    />
  );
}

const RUNNING_LINES = /is working…|Thinking…|Using |Reading the results…|Asking |Choosing who/;

describe("MessageBubble — the progress line", () => {
  it("starts on the generic line, naming the app", () => {
    render(bubble(turn()));
    expect(screen.getByText("Acme Assistant is working…")).toBeTruthy();
  });

  it.each([
    [{ kind: "routing" }, "Choosing who should answer…"],
    [{ kind: "thinking" }, "Thinking…"],
    [{ kind: "using_tool", serverName: "Gmail" }, "Using Gmail…"],
    [{ kind: "reading_results" }, "Reading the results…"],
    [{ kind: "consulting", personaName: "Finance" }, "Asking Finance…"],
  ] as const)("shows %j as %s", (progress, text) => {
    render(bubble(turn({ progress })));
    expect(screen.getByText(text)).toBeTruthy();
    expect(screen.queryByText("Acme Assistant is working…")).toBeNull();
  });

  it("changes as frames arrive, in one place, with no live region", () => {
    const { rerender } = render(bubble(turn()));
    rerender(bubble(turn({ progress: { kind: "thinking" } })));
    const el = screen.getByText("Thinking…");
    expect(el.closest("[aria-live]")).toBeNull();
    rerender(bubble(turn({ progress: { kind: "using_tool", serverName: "Gmail" } })));
    expect(screen.queryByText("Thinking…")).toBeNull();
    expect(screen.getByText("Using Gmail…")).toBeTruthy();
    expect(screen.getByText("Using Gmail…").closest("[aria-live]")).toBeNull();
  });

  it("keeps the old line's styling", () => {
    render(bubble(turn({ progress: { kind: "thinking" } })));
    expect(screen.getByText("Thinking…")).toHaveStyle({ fontStyle: "italic" });
  });

  it.each([
    ["waiting to start", { waiting: "capacity" as const }],
    ["paused for the desktop", { pausedFor: "desktop" as const }],
    ["paused at the tool limit", { pausedFor: "tool_limit" as const }],
    ["text streaming", { responseText: "Here is" }],
    ["regenerating", { regenerating: "same" as const, regenerationReason: "model_error" as const }],
    ["needing consent", { status: "needs_consent" as const }],
    ["needing a credential", { status: "needs_credential" as const }],
    ["done", { status: "done" as const, responseText: "ok" }],
    ["failed", { status: "error" as const, errorDetail: "boom" }],
  ])("gives way when the turn is %s", (_name, over) => {
    render(bubble(turn({ progress: { kind: "using_tool", serverName: "Gmail" }, ...over })));
    expect(screen.queryByText(RUNNING_LINES)).toBeNull();
  });

  it.each([
    ["a retry line", { recovery: "retrying" as const }],
    [
      "a retry countdown",
      {
        recovery: "retrying" as const,
        retryWait: { attempt: 1, maxAttempts: 2, waitMs: 5000, deadline: Date.now() + 5000 },
      },
    ],
    ["a switch to the backup model", { recovery: "fallback" as const }],
    [
      "a sandbox start",
      { environmentStarts: [{ key: "e1", environment: "Blender", state: "starting" as const }] },
    ],
    [
      "a failed sandbox start",
      {
        environmentStarts: [
          { key: "e1", environment: "Blender", state: "failed" as const, message: "No capacity." },
        ],
      },
    ],
  ])("gives way to %s, generic wording included", (_name, over) => {
    render(bubble(turn({ progress: { kind: "thinking" }, ...over })));
    expect(screen.queryByText(RUNNING_LINES)).toBeNull();
  });

  it("is back once the more specific line is gone", () => {
    const { rerender } = render(
      bubble(turn({ recovery: "retrying", progress: { kind: "thinking" } }))
    );
    expect(screen.queryByText("Thinking…")).toBeNull();
    rerender(bubble(turn({ progress: { kind: "thinking" } })));
    expect(screen.getByText("Thinking…")).toBeTruthy();
  });

  it("is not shown with Detailed view on", () => {
    render(bubble(turn({ progress: { kind: "thinking" } }), { detailedView: true }));
    expect(screen.queryByText(RUNNING_LINES)).toBeNull();
  });
});

describe("MessageBubble — the turn's dot", () => {
  it("is absent unless the turn is the latest", () => {
    render(bubble(turn()));
    expect(screen.queryByRole("img")).toBeNull();
  });

  it.each([
    ["a running turn", {}, "Working"],
    ["a waiting turn", { waiting: "capacity" as const }, "Working"],
    ["a turn paused for the desktop", { pausedFor: "desktop" as const }, "Needs your input"],
    ["a turn needing consent", { status: "needs_consent" as const }, "Needs your input"],
    ["a finished turn", { status: "done" as const, responseText: "ok" }, "Results ready"],
    ["a failed turn", { status: "error" as const, errorDetail: "boom" }, "Failed"],
    ["a stopped turn", { status: "error" as const, stopped: true }, "Stopped"],
  ])("labels %s", (_name, over, label) => {
    render(bubble(turn(over), { showActivity: true }));
    const dot = screen.getByRole("img", { name: label });
    expect(dot).toHaveAttribute("title", label);
    expect(dot.className).toBe("chat-activity-dot");
  });

  it("shows in Detailed view too, without the progress line", () => {
    render(
      bubble(turn({ progress: { kind: "thinking" } }), { detailedView: true, showActivity: true })
    );
    expect(screen.getByRole("img", { name: "Working" })).toBeTruthy();
    expect(screen.queryByText(RUNNING_LINES)).toBeNull();
  });

  it("sits beside the persona pill", () => {
    render(
      bubble(turn({ persona: { id: "p1", name: "Finance", iconUrl: null } }), {
        showActivity: true,
      })
    );
    const pill = screen.getByTestId("persona-indicator");
    expect(pill.parentElement).toContainElement(screen.getByRole("img", { name: "Working" }));
  });

  it("a turn running elsewhere (hydrated: status done) reads Working beside the still-working line, Failed once its heartbeat is stale", () => {
    const hydrate = (ageMs: number) =>
      buildHydratedTurns(
        [
          {
            ...message(1, "user", "q"),
            retry: { allowed: false, running: true, wrote_tools: null, heartbeat_age_ms: ageMs },
          },
        ],
        Date.now()
      )[0];
    const fresh = hydrate(5_000);
    expect(fresh).toMatchObject({ status: "done", stillRunning: true });
    const { unmount } = render(bubble(fresh, { showActivity: true }));
    expect(screen.getByTestId("last-seen-alive-text").textContent).toMatch(
      /Still working on another device or tab/
    );
    expect(screen.getByRole("img", { name: "Working" })).toBeTruthy();
    expect(screen.queryByRole("img", { name: "Results ready" })).toBeNull();
    unmount();
    render(bubble(hydrate(HEARTBEAT_STALE_MS + 1_000), { showActivity: true }));
    expect(screen.getByTestId("last-seen-alive-text").textContent).toMatch(/This answer stopped/);
    expect(screen.getByRole("img", { name: "Failed" })).toBeTruthy();
  });

  it("the dot flips to Failed in the same render the line says 'This answer stopped' as the age ticks", () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "Date"] });
    try {
      const turn = buildHydratedTurns(
        [
          {
            ...message(1, "user", "q"),
            retry: {
              allowed: false,
              running: true,
              wrote_tools: null,
              heartbeat_age_ms: HEARTBEAT_STALE_MS - 2_000,
            },
          },
        ],
        Date.now()
      )[0];
      render(bubble(turn, { showActivity: true }));
      const line = () => screen.getByTestId("last-seen-alive-text").textContent;
      expect(line()).toMatch(/Still working on another device or tab/);
      expect(screen.getByRole("img", { name: "Working" })).toBeTruthy();
      act(() => {
        vi.advanceTimersByTime(3_000);
      });
      // One render: the line and the dot agree.
      expect(line()).toMatch(/This answer stopped/);
      expect(screen.getByRole("img", { name: "Failed" })).toBeTruthy();
      expect(screen.queryByRole("img", { name: "Working" })).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
});
