/**
 * Thin test for DeleteGroupConfirmModal on top of the shared ConfirmModal
 * — proves the type-DELETE gate still drives `confirmDisabled`
 * correctly. ConfirmModal's own accessibility behavior is covered by
 * ConfirmModal.test.tsx.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import DeleteGroupConfirmModal from "./DeleteGroupConfirmModal";

describe("DeleteGroupConfirmModal", () => {
  it("keeps Delete all disabled until the input reads exactly DELETE", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    render(
      <DeleteGroupConfirmModal
        groupName="Analyst"
        count={3}
        onConfirm={onConfirm}
        onCancel={vi.fn()}
      />
    );

    const confirmBtn = screen.getByRole("button", { name: "Delete all" });
    expect(confirmBtn).toBeDisabled();

    const input = screen.getByPlaceholderText("Type DELETE");
    await user.type(input, "delete");
    expect(confirmBtn).toBeDisabled();

    await user.clear(input);
    await user.type(input, "DELETE");
    expect(confirmBtn).not.toBeDisabled();

    await user.click(confirmBtn);
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("names the group and the count, and says what is kept", () => {
    render(
      <DeleteGroupConfirmModal
        groupName="Analyst & Planner"
        count={3}
        onConfirm={vi.fn()}
        onCancel={vi.fn()}
      />
    );
    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).toContain("3 conversations in Analyst & Planner");
    expect(dialog.textContent).toContain("Pinned conversations and automation run logs are kept");
  });

  it("a persona group also says its automation result threads are kept", () => {
    render(
      <DeleteGroupConfirmModal
        groupName="Finance"
        count={3}
        keepsResultThreads
        onConfirm={vi.fn()}
        onCancel={vi.fn()}
      />
    );
    expect(screen.getByRole("dialog").textContent).toContain(
      "automation run logs, and automation result threads, are kept"
    );
  });

  it("uses the singular for one conversation", () => {
    render(
      <DeleteGroupConfirmModal groupName="Solo" count={1} onConfirm={vi.fn()} onCancel={vi.fn()} />
    );
    expect(screen.getByRole("dialog").textContent).toContain("1 conversation in Solo and its");
  });

  it("focuses the input on mount, not the Cancel button", () => {
    render(
      <DeleteGroupConfirmModal
        groupName="Analyst"
        count={3}
        onConfirm={vi.fn()}
        onCancel={vi.fn()}
      />
    );
    expect(document.activeElement).toBe(screen.getByPlaceholderText("Type DELETE"));
  });
});
