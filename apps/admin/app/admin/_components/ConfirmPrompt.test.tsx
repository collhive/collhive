/**
 * Tests for ConfirmPrompt — renders the tool + arguments, invokes the
 * approve/decline callbacks, and disables both buttons after the first click
 * to prevent a double-send of the confirm_reply frame.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ConfirmPrompt } from "./ConfirmPrompt";

const pending = {
  requestId: "req-1",
  tool: "delete_skill",
  arguments: { skill_id: "abc-123", name: "Delete a widget" },
};

describe("ConfirmPrompt", () => {
  it("renders the tool name and human-readable arguments", () => {
    render(<ConfirmPrompt pending={pending} onApprove={vi.fn()} onDecline={vi.fn()} />);

    expect(screen.getByText("delete_skill")).toBeInTheDocument();
    expect(screen.getByText("abc-123")).toBeInTheDocument();
    expect(screen.getByText("Delete a widget")).toBeInTheDocument();
  });

  it("invokes onApprove when Approve is clicked", () => {
    const onApprove = vi.fn();
    render(<ConfirmPrompt pending={pending} onApprove={onApprove} onDecline={vi.fn()} />);

    fireEvent.click(screen.getByRole("button", { name: /approve/i }));

    expect(onApprove).toHaveBeenCalledTimes(1);
  });

  it("invokes onDecline when Decline is clicked", () => {
    const onDecline = vi.fn();
    render(<ConfirmPrompt pending={pending} onApprove={vi.fn()} onDecline={onDecline} />);

    fireEvent.click(screen.getByRole("button", { name: /decline/i }));

    expect(onDecline).toHaveBeenCalledTimes(1);
  });

  it("disables both buttons after a click to prevent a double reply", () => {
    const onApprove = vi.fn();
    render(<ConfirmPrompt pending={pending} onApprove={onApprove} onDecline={vi.fn()} />);

    const approveButton = screen.getByRole("button", { name: /approve/i });
    const declineButton = screen.getByRole("button", { name: /decline/i });

    fireEvent.click(approveButton);
    fireEvent.click(approveButton);
    fireEvent.click(declineButton);

    expect(onApprove).toHaveBeenCalledTimes(1);
    expect(approveButton).toBeDisabled();
    expect(declineButton).toBeDisabled();
  });

  it("renders a tool's details as a table, with its notes", () => {
    const withDetails = {
      requestId: "req-2",
      tool: "refresh_models_from_provider",
      arguments: { provider_id: "p1" },
      details: {
        columns: ["Model", "Field", "Current", "Provider", "Source"],
        rows: [["vendor/alpha", "Context window", "100000", "200000", "provider"]],
        notes: ["vendor/gone: not found at the provider — left unchanged."],
      },
    };
    render(<ConfirmPrompt pending={withDetails} onApprove={vi.fn()} onDecline={vi.fn()} />);

    const table = screen.getByRole("table", { name: "What will change" });
    expect(table).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Provider" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "200000" })).toBeInTheDocument();
    expect(screen.getByText(/vendor\/gone: not found at the provider/)).toBeInTheDocument();
  });
});
