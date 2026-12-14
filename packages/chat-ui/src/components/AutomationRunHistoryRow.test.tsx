import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import AutomationRunHistoryRow from "./AutomationRunHistoryRow";

function makeRun(overrides: Record<string, unknown> = {}) {
  return {
    id: "run-1",
    trigger: "scheduled",
    started_at: "2026-08-24T09:00:00Z",
    finished_at: "2026-08-24T09:01:00Z",
    status: "success",
    error: null,
    token_usage: { input_tokens: 10000, output_tokens: 2400 },
    conversation_id: "conv-1",
    cut_off_steps: 0,
    ...overrides,
  };
}

describe("AutomationRunHistoryRow", () => {
  it("shows 'open thread ›' and calls onOpenThread with the conversation id when a delivery exists", () => {
    const onOpenThread = vi.fn();
    render(<AutomationRunHistoryRow run={makeRun()} onOpenThread={onOpenThread} />);

    expect(screen.getByText("ok")).toBeTruthy();
    expect(screen.getByText("12.4k tokens")).toBeTruthy();
    fireEvent.click(screen.getByText("open thread ›"));
    expect(onOpenThread).toHaveBeenCalledWith("conv-1");
  });

  it("formats the date/time with this table's own middle-dot separator (shares runFormatting.formatRunDateTime, parameterized, not a hand-rolled local copy)", () => {
    render(<AutomationRunHistoryRow run={makeRun()} onOpenThread={vi.fn()} />);
    expect(screen.getByText("Mon 24 Aug · 09:00")).toBeTruthy();
  });

  it("labels the thread link with the run's own date (disambiguates repeated 'open thread ›' names)", () => {
    render(<AutomationRunHistoryRow run={makeRun()} onOpenThread={vi.fn()} />);
    expect(
      screen.getByRole("button", { name: /Open the thread for the run on Mon 24 Aug/ })
    ).toBeTruthy();
  });

  it("shows the sanitized error text instead of a thread link for a failed run with no delivery", () => {
    render(
      <AutomationRunHistoryRow
        run={makeRun({
          status: "error",
          conversation_id: null,
          error: "a mutating skill was refused under the read-only ceiling — nothing was changed",
        })}
        onOpenThread={vi.fn()}
      />
    );

    // The canonical formatStatusLabel renders "error"
    // for AutomationRunStatus.ERROR (matching DeliveryThreadStrip) — no
    // longer this row's own drifted "failed" wording.
    expect(screen.getByText("error")).toBeTruthy();
    expect(screen.queryByText("open thread ›")).toBeNull();
    expect(
      screen.getByText(
        "a mutating skill was refused under the read-only ceiling — nothing was changed"
      )
    ).toBeTruthy();
  });

  it("a 'running' status is neither ok NOR error-colored", () => {
    render(<AutomationRunHistoryRow run={makeRun({ status: "running" })} onOpenThread={vi.fn()} />);
    const statusEl = screen.getByText("running");
    expect(statusEl).toBeTruthy();
    expect(statusEl.getAttribute("style")).not.toContain("var(--color-error)");
  });

  it("never shows the error line when a thread exists, even if error happens to be set", () => {
    render(
      <AutomationRunHistoryRow
        run={makeRun({ conversation_id: "conv-2", error: "should not render" })}
        onOpenThread={vi.fn()}
      />
    );

    expect(screen.queryByText("should not render")).toBeNull();
  });

  it("warns when an AI step of the run was cut off by the model's output limit", () => {
    const { rerender } = render(
      <AutomationRunHistoryRow run={makeRun({ cut_off_steps: 1 })} onOpenThread={vi.fn()} />
    );
    // The run itself still reads ok — the partial output flowed on.
    expect(screen.getByText("ok")).toBeTruthy();
    expect(screen.getByTestId("run-history-cut-off-run-1").textContent).toBe(
      "Cut off — one step's answer reached the model's length limit, so it may be incomplete."
    );
    rerender(
      <AutomationRunHistoryRow run={makeRun({ cut_off_steps: 3 })} onOpenThread={vi.fn()} />
    );
    expect(screen.getByTestId("run-history-cut-off-run-1").textContent).toContain(
      "3 steps' answers reached"
    );
    rerender(<AutomationRunHistoryRow run={makeRun()} onOpenThread={vi.fn()} />);
    expect(screen.queryByTestId("run-history-cut-off-run-1")).toBeNull();
  });
});
