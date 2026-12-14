/**
 * The automations list row: "Needs tool approval" when a step of the owner's own
 * automation has a tool they have not approved.
 */
import type { AutomationOut } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import AutomationRow from "./AutomationRow";

const automation = (over: Partial<AutomationOut> = {}) =>
  ({
    id: "a-1",
    display_name: "Daily Digest",
    enabled: true,
    status: "active",
    steps: [],
    ...over,
  }) as AutomationOut;

function renderRow(a: AutomationOut) {
  return render(
    <AutomationRow
      automation={a}
      onToggle={vi.fn()}
      toggling={false}
      confirming={false}
      onConfirmDelete={vi.fn()}
      onCancelDelete={vi.fn()}
      onConfirmDeleteFinal={vi.fn()}
      deleting={false}
      onRun={vi.fn()}
      running={false}
    />
  );
}

describe("AutomationRow - tool approval", () => {
  it("says 'Needs tool approval' when a tool of a step is not approved", () => {
    renderRow(automation({ needs_tool_approval: true }));
    expect(screen.getByTestId("automation-needs-tool-approval").textContent).toBe(
      "Needs tool approval"
    );
  });

  it("says nothing otherwise", () => {
    renderRow(automation({ needs_tool_approval: false }));
    expect(screen.queryByTestId("automation-needs-tool-approval")).toBeNull();
  });
});
