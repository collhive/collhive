/**
 * Thin test for DeleteBlueprintModal on top of the shared ConfirmModal
 * — ConfirmModal's own accessibility behavior is covered by its own
 * test in packages/chat-ui.
 */
import type { BlueprintAdminListItem } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AdminAuthWrapper, jsonResponse } from "@/test-support/adminModalTest";
import { DeleteBlueprintModal } from "./DeleteBlueprintModal";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const blueprint = { id: "bp-1", display_name: "Daily Digest" } as BlueprintAdminListItem;

describe("DeleteBlueprintModal", () => {
  beforeEach(() => {
    fetchStub.mockReset();
  });

  it("renders an accessible dialog naming the blueprint, and calls onClose on Cancel", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<DeleteBlueprintModal blueprint={blueprint} onClose={onClose} onDeleted={vi.fn()} />, {
      wrapper: AdminAuthWrapper,
    });

    expect(screen.getByRole("dialog")).toHaveAccessibleName("Delete Blueprint");
    expect(screen.getByText("Daily Digest")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("surfaces the 409 in-use explanation verbatim", async () => {
    const user = userEvent.setup();
    fetchStub.mockResolvedValueOnce(
      jsonResponse(
        { detail: "Cannot delete this blueprint: 1 user(s) currently have it enabled." },
        409
      )
    );
    render(<DeleteBlueprintModal blueprint={blueprint} onClose={vi.fn()} onDeleted={vi.fn()} />, {
      wrapper: AdminAuthWrapper,
    });

    await user.click(screen.getByRole("button", { name: "Delete" }));
    expect(await screen.findByTestId("delete-blueprint-error")).toHaveTextContent(
      "Cannot delete this blueprint: 1 user(s) currently have it enabled."
    );
  });

  it("calls onDeleted on a successful delete", async () => {
    const user = userEvent.setup();
    fetchStub.mockResolvedValueOnce(jsonResponse(null, 200));
    const onDeleted = vi.fn();
    render(<DeleteBlueprintModal blueprint={blueprint} onClose={vi.fn()} onDeleted={onDeleted} />, {
      wrapper: AdminAuthWrapper,
    });

    await user.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(onDeleted).toHaveBeenCalledTimes(1));
  });
});
