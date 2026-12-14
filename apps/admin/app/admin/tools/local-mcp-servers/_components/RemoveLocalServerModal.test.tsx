/**
 * Thin test for RemoveLocalServerModal on top of the shared ConfirmModal
 * — ConfirmModal's own accessibility behavior is covered by its own
 * test in packages/chat-ui.
 */
import type { LocalMcpServerResponse } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AdminAuthWrapper, jsonResponse } from "@/test-support/adminModalTest";
import { RemoveLocalServerModal } from "./RemoveLocalServerModal";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const server = { id: "s-1", display_name: "Local Filesystem" } as LocalMcpServerResponse;

describe("RemoveLocalServerModal", () => {
  beforeEach(() => {
    fetchStub.mockReset();
  });

  it("renders an accessible dialog naming the server, and calls onClose on Cancel", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<RemoveLocalServerModal server={server} onClose={onClose} onDeleted={vi.fn()} />, {
      wrapper: AdminAuthWrapper,
    });

    expect(screen.getByRole("dialog")).toHaveAccessibleName("Remove Local MCP Server");
    expect(screen.getByText("Local Filesystem")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("explains a 409-in-use failure in plain language", async () => {
    const user = userEvent.setup();
    fetchStub.mockResolvedValueOnce(jsonResponse({ detail: "409: skills in use" }, 409));
    render(<RemoveLocalServerModal server={server} onClose={vi.fn()} onDeleted={vi.fn()} />, {
      wrapper: AdminAuthWrapper,
    });

    await user.click(screen.getByRole("button", { name: "Remove" }));
    expect(
      await screen.findByText(
        "This server cannot be deleted because skills are still assigned to it. Remove those skills first."
      )
    ).toBeInTheDocument();
  });

  it("calls onDeleted on a successful delete", async () => {
    const user = userEvent.setup();
    fetchStub.mockResolvedValueOnce(jsonResponse(null, 200));
    const onDeleted = vi.fn();
    render(<RemoveLocalServerModal server={server} onClose={vi.fn()} onDeleted={onDeleted} />, {
      wrapper: AdminAuthWrapper,
    });

    await user.click(screen.getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(onDeleted).toHaveBeenCalledTimes(1));
  });
});
