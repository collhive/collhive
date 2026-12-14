/**
 * Thin test for DeleteConversationModal on top of the shared ConfirmModal
 * — accessibility behavior itself is covered by ConfirmModal.test.tsx.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import DeleteConversationModal from "./DeleteConversationModal";

describe("DeleteConversationModal", () => {
  it("calls onConfirm and onCancel", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    render(<DeleteConversationModal onConfirm={onConfirm} onCancel={onCancel} />);

    expect(screen.getByRole("dialog")).toHaveAccessibleName("Delete this conversation?");
    await user.click(screen.getByRole("button", { name: "Delete" }));
    expect(onConfirm).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCancel).toHaveBeenCalledTimes(1);
  });
});
