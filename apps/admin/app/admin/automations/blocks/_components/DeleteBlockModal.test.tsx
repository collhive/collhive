/**
 * Thin test for DeleteBlockModal on top of the shared ConfirmModal —
 * proves the props/error-surfacing wiring; ConfirmModal's own accessibility
 * behavior (Escape/focus-trap/focus-restore) is covered by its own test in
 * packages/chat-ui.
 */
import type { BlockResponse } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AdminAuthWrapper, jsonResponse } from "@/test-support/adminModalTest";
import { DeleteBlockModal } from "./DeleteBlockModal";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const block = { id: "blk-1", display_name: "Send Slack message" } as BlockResponse;

describe("DeleteBlockModal", () => {
  beforeEach(() => {
    fetchStub.mockReset();
  });

  it("renders an accessible dialog naming the block, and calls onClose on Cancel", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<DeleteBlockModal block={block} onClose={onClose} onDeleted={vi.fn()} />, {
      wrapper: AdminAuthWrapper,
    });

    expect(screen.getByRole("dialog")).toHaveAccessibleName("Delete Block");
    expect(screen.getByText("Send Slack message")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("calls onDeleted on a successful delete", async () => {
    const user = userEvent.setup();
    fetchStub.mockResolvedValueOnce(jsonResponse(null, 200));
    const onDeleted = vi.fn();
    render(<DeleteBlockModal block={block} onClose={vi.fn()} onDeleted={onDeleted} />, {
      wrapper: AdminAuthWrapper,
    });

    await user.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(onDeleted).toHaveBeenCalledTimes(1));
  });

  it("surfaces the backend's 409 message verbatim instead of a generic failure", async () => {
    const user = userEvent.setup();
    fetchStub.mockResolvedValueOnce(
      jsonResponse({ detail: "This block is referenced by 2 automation step(s)." }, 409)
    );
    render(<DeleteBlockModal block={block} onClose={vi.fn()} onDeleted={vi.fn()} />, {
      wrapper: AdminAuthWrapper,
    });

    await user.click(screen.getByRole("button", { name: "Delete" }));
    expect(await screen.findByTestId("delete-block-error")).toHaveTextContent(
      "This block is referenced by 2 automation step(s)."
    );
  });
});
