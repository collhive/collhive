/**
 * Thin test for DeleteSkillModal on top of the shared ConfirmModal —
 * proves the props are wired through correctly; ConfirmModal's own
 * accessibility behavior (Escape/focus-trap/focus-restore) is covered by
 * ConfirmModal.test.tsx.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import DeleteSkillModal from "./DeleteSkillModal";

describe("DeleteSkillModal", () => {
  it("shows the skill name in the title and calls onConfirm/onCancel", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    render(
      <DeleteSkillModal
        skillName="Invoice lookup"
        onConfirm={onConfirm}
        onCancel={onCancel}
        deleting={false}
      />
    );

    expect(screen.getByRole("dialog")).toHaveAccessibleName('Delete "Invoice lookup"?');
    await user.click(screen.getByRole("button", { name: "Delete" }));
    expect(onConfirm).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("shows a busy label and disables both buttons while deleting", () => {
    render(<DeleteSkillModal skillName="X" onConfirm={vi.fn()} onCancel={vi.fn()} deleting />);
    expect(screen.getByRole("button", { name: "Deleting…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
  });
});
