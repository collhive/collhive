/**
 * Continue / ↻ Retry on a failed run's row in Recent runs: the row shows what the server offers (`can_retry`,
 * `can_continue`), passes the run to the handlers, and shows neither on a run
 * that offers none.
 */
import type { AutomationRunOut } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import AutomationRunHistoryRow from "./AutomationRunHistoryRow";

function run(overrides: Partial<AutomationRunOut> = {}): AutomationRunOut {
  return {
    id: "run-9",
    trigger: "webhook",
    started_at: "2026-10-20T09:00:00Z",
    finished_at: "2026-10-20T09:01:00Z",
    status: "error",
    error: "The automation hit an unexpected error.",
    token_usage: null,
    conversation_id: null,
    can_retry: true,
    can_continue: true,
    wrote: false,
    wrote_tools: [],
    ...overrides,
  } as AutomationRunOut;
}

function renderRow(r: AutomationRunOut, withHandlers = true) {
  const onRetry = vi.fn();
  const onContinue = vi.fn();
  render(
    <AutomationRunHistoryRow
      run={r}
      onOpenThread={vi.fn()}
      onRetry={withHandlers ? onRetry : undefined}
      onContinue={withHandlers ? onContinue : undefined}
    />
  );
  return { onRetry, onContinue };
}

describe("AutomationRunHistoryRow — Retry / Continue", () => {
  it("a failed run offers both, and the handlers receive the run", async () => {
    const r = run();
    const { onRetry, onContinue } = renderRow(r);
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(onContinue).toHaveBeenCalledWith(r);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledWith(r);
  });

  it("after an edit only Retry shows", () => {
    renderRow(run({ can_continue: false }));
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
  });

  it("a run that wrote asks first, naming what it wrote", async () => {
    const { onRetry } = renderRow(run({ wrote: true, wrote_tools: ["chat delivery"] }));
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.getByTestId("retry-confirm").textContent).toContain(
      "This run already ran chat delivery"
    );
    expect(onRetry).not.toHaveBeenCalled();
  });

  it("a successful run, or one past 7 days, shows no controls", () => {
    renderRow(run({ status: "success", can_retry: false, can_continue: false }));
    expect(screen.queryByTestId("run-redo-controls")).toBeNull();
  });

  it("shows nothing without the handlers", () => {
    renderRow(run(), false);
    expect(screen.queryByTestId("run-redo-controls")).toBeNull();
  });
});
