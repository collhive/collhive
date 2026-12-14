/**
 * Continue and ↻ Retry on a failed automation run: which controls
 * show, Continue repeating nothing (no confirm), and ↻ Retry's inline confirm
 * naming what the run already wrote ("This run already ran …").
 */
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import AutomationRunRedoControls from "./AutomationRunRedoControls";

function renderControls(props: Partial<Parameters<typeof AutomationRunRedoControls>[0]> = {}) {
  const onRetry = vi.fn();
  const onContinue = vi.fn();
  render(
    <AutomationRunRedoControls
      canRetry
      canContinue
      wroteTools={[]}
      disabled={false}
      onRetry={onRetry}
      onContinue={onContinue}
      {...props}
    />
  );
  return { onRetry, onContinue };
}

describe("AutomationRunRedoControls", () => {
  it("renders nothing when neither is offered", () => {
    renderControls({ canRetry: false, canContinue: false });
    expect(screen.queryByTestId("run-redo-controls")).toBeNull();
  });

  it("offers both; Continue asks nothing, Retry runs at once when the run wrote nothing", async () => {
    const { onRetry, onContinue } = renderControls();
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(onContinue).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("offers Retry alone after an edit (no Continue)", () => {
    renderControls({ canContinue: false });
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
  });

  it("Continue shows even with writes — and asks no confirm", async () => {
    const { onContinue } = renderControls({ wroteTools: ["chat delivery"] });
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(onContinue).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("retry-confirm")).toBeNull();
  });

  it("asks 'This run already ran … — retry anyway?' when the run wrote; Cancel runs nothing", async () => {
    const { onRetry } = renderControls({
      wroteTools: ["chat delivery", "create_order (Inventory)"],
    });
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    const confirm = screen.getByTestId("retry-confirm");
    expect(confirm.textContent).toContain("This run already ran");
    expect(confirm.textContent).toContain("chat delivery");
    expect(confirm.textContent).toContain("create_order (Inventory)");
    expect(onRetry).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onRetry).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await userEvent.click(
      within(screen.getByTestId("retry-confirm")).getByRole("button", { name: "Retry" })
    );
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("asks the generic question when the writes are unknown", async () => {
    renderControls({ wroteTools: null });
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.getByTestId("retry-confirm").textContent).toContain(
      "This run may already have run tools"
    );
  });

  it("is disabled while a Retry or Continue of the automation is going", async () => {
    const { onRetry, onContinue } = renderControls({ disabled: true });
    const cont = screen.getByRole("button", { name: "Continue" });
    const retry = screen.getByRole("button", { name: "Retry" });
    expect(cont).toBeDisabled();
    expect(retry).toBeDisabled();
    await userEvent.click(cont);
    await userEvent.click(retry);
    expect(onContinue).not.toHaveBeenCalled();
    expect(onRetry).not.toHaveBeenCalled();
  });
});
