/**
 * The step tool-approval dialog: one checkbox row per tool that writes or asks
 * ("{label} on {server}"), already-approved ones preselected, the webhook
 * warning, "Approve selected" sends the whole checked set, "Not now" sends nothing.
 */
import type { StepToolAsksOut } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import AutomationToolApprovalDialog from "./AutomationToolApprovalDialog";
import AutomationToolApprovalHint from "./AutomationToolApprovalHint";

const asks = (over: Partial<StepToolAsksOut> = {}): StepToolAsksOut => ({
  step_id: "s-1",
  webhook_triggered: false,
  needs_approval: true,
  tools: [
    {
      mcp_server_id: "srv-1",
      server: "Inventory",
      mcp_tool: "transfer",
      label: "Transfer money",
      approved: true,
      reason: "workspace",
      writes: true,
    },
    {
      mcp_server_id: "srv-1",
      server: "Inventory",
      mcp_tool: "close",
      label: "Close account",
      approved: false,
      reason: "write",
      writes: true,
    },
    {
      mcp_server_id: "srv-2",
      server: "Notes",
      mcp_tool: "peek",
      label: "Peek at notes",
      approved: false,
      reason: "tool",
      writes: false,
    },
  ],
  ...over,
});

describe("AutomationToolApprovalDialog", () => {
  it("renders the copy, a row per tool, and preselects the already-approved ones", () => {
    render(<AutomationToolApprovalDialog asks={asks()} onApprove={vi.fn()} onCancel={vi.fn()} />);
    expect(screen.getByText("Approve tools for this step")).toBeTruthy();
    expect(
      screen.getByText(
        "These tools make changes, or ask for approval before they run. Nobody can approve them while this automation runs on its own, so approve the ones this step may use. A tool you leave unapproved is skipped, and the run says so."
      )
    ).toBeTruthy();
    expect((screen.getByLabelText("Transfer money on Inventory") as HTMLInputElement).checked).toBe(
      true
    );
    expect((screen.getByLabelText("Close account on Inventory") as HTMLInputElement).checked).toBe(
      false
    );
    expect(screen.queryByTestId("tool-approval-webhook-warning")).toBeNull();
  });

  it("says whether each tool makes changes or only asks before running", () => {
    render(<AutomationToolApprovalDialog asks={asks()} onApprove={vi.fn()} onCancel={vi.fn()} />);
    const kinds = screen.getAllByTestId("tool-approval-kind").map((k) => k.textContent?.trim());
    expect(kinds).toEqual(["(makes changes)", "(makes changes)", "(asks before running)"]);
  });

  it("tells the owner when the workspace does not allow automations to write", () => {
    const { rerender } = render(
      <AutomationToolApprovalDialog asks={asks()} onApprove={vi.fn()} onCancel={vi.fn()} />
    );
    expect(screen.queryByTestId("tool-approval-writes-off")).toBeNull();
    rerender(
      <AutomationToolApprovalDialog
        asks={asks({ writes_allowed: false })}
        onApprove={vi.fn()}
        onCancel={vi.fn()}
      />
    );
    expect(screen.getByTestId("tool-approval-writes-off").textContent).toContain(
      "does not allow automations to write"
    );
  });

  it("shows the webhook warning as an alert", () => {
    render(
      <AutomationToolApprovalDialog
        asks={asks({ webhook_triggered: true })}
        onApprove={vi.fn()}
        onCancel={vi.fn()}
      />
    );
    const warning = screen.getByTestId("tool-approval-webhook-warning");
    expect(warning.getAttribute("role")).toBe("alert");
    expect(warning.textContent).toBe(
      "This automation starts from a webhook, so content from outside can drive these tools. Approve only what you are sure about."
    );
  });

  it("Approve selected sends the checked set plus the kept approved ones", async () => {
    const user = userEvent.setup({ delay: null });
    const onApprove = vi.fn();
    render(<AutomationToolApprovalDialog asks={asks()} onApprove={onApprove} onCancel={vi.fn()} />);
    await user.click(screen.getByLabelText("Close account on Inventory"));
    await user.click(screen.getByRole("button", { name: "Approve selected" }));
    expect(onApprove).toHaveBeenCalledWith([
      { mcp_server_id: "srv-1", mcp_tool: "transfer" },
      { mcp_server_id: "srv-1", mcp_tool: "close" },
    ]);
  });

  it("unchecking an approved tool drops it from the set", async () => {
    const user = userEvent.setup({ delay: null });
    const onApprove = vi.fn();
    render(<AutomationToolApprovalDialog asks={asks()} onApprove={onApprove} onCancel={vi.fn()} />);
    await user.click(screen.getByLabelText("Transfer money on Inventory"));
    await user.click(screen.getByRole("button", { name: "Approve selected" }));
    expect(onApprove).toHaveBeenCalledWith([]);
  });

  it("Not now sends nothing", async () => {
    const user = userEvent.setup({ delay: null });
    const onApprove = vi.fn();
    const onCancel = vi.fn();
    render(
      <AutomationToolApprovalDialog asks={asks()} onApprove={onApprove} onCancel={onCancel} />
    );
    await user.click(screen.getByRole("button", { name: "Not now" }));
    expect(onCancel).toHaveBeenCalled();
    expect(onApprove).not.toHaveBeenCalled();
  });

  it("shows an error inline", () => {
    render(
      <AutomationToolApprovalDialog
        asks={asks()}
        error="Could not save the approval. Try again."
        onApprove={vi.fn()}
        onCancel={vi.fn()}
      />
    );
    expect(screen.getByRole("alert").textContent).toBe("Could not save the approval. Try again.");
  });
});

describe("AutomationToolApprovalHint", () => {
  it("renders nothing without steps and a reopening button with them", async () => {
    const user = userEvent.setup({ delay: null });
    const onOpen = vi.fn();
    const { rerender } = render(<AutomationToolApprovalHint steps={[]} onOpen={onOpen} />);
    expect(screen.queryByTestId("tool-approval-hint")).toBeNull();
    rerender(
      <AutomationToolApprovalHint steps={[{ stepId: "s-1", title: "Step 1" }]} onOpen={onOpen} />
    );
    await user.click(screen.getByRole("button", { name: "Needs tool approval" }));
    expect(onOpen).toHaveBeenCalledWith("s-1");
  });
});
