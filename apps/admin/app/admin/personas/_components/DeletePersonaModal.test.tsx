/**
 * Thin test for DeletePersonaModal on top of the shared ConfirmModal
 * — ConfirmModal's own accessibility behavior is covered by its own test in
 * packages/chat-ui.
 */
import type { PersonaListItem } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AdminAuthWrapper, jsonResponse } from "@/test-support/adminModalTest";
import { DeletePersonaModal } from "./DeletePersonaModal";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const persona = { id: "p-1", name: "Finance Assistant" } as PersonaListItem;

describe("DeletePersonaModal", () => {
  beforeEach(() => {
    fetchStub.mockReset();
  });

  it("renders an accessible dialog naming the persona, and calls onClose on Cancel", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<DeletePersonaModal persona={persona} onClose={onClose} onDeleted={vi.fn()} />, {
      wrapper: AdminAuthWrapper,
    });

    expect(screen.getByRole("dialog")).toHaveAccessibleName("Delete Persona");
    expect(screen.getByText("Finance Assistant")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("warns with a bare count when employees' own automations on the persona go with it", () => {
    const withAutomations = { ...persona, employee_automation_count: 3 } as PersonaListItem;
    render(<DeletePersonaModal persona={withAutomations} onClose={vi.fn()} onDeleted={vi.fn()} />, {
      wrapper: AdminAuthWrapper,
    });
    expect(screen.getByTestId("delete-persona-employee-automations")).toHaveTextContent(
      "This also deletes 3 employee automations."
    );
  });

  it("uses the singular for one employee automation", () => {
    render(
      <DeletePersonaModal
        persona={{ ...persona, employee_automation_count: 1 } as PersonaListItem}
        onClose={vi.fn()}
        onDeleted={vi.fn()}
      />,
      { wrapper: AdminAuthWrapper }
    );
    expect(screen.getByTestId("delete-persona-employee-automations")).toHaveTextContent(
      "This also deletes 1 employee automation."
    );
  });

  it("says nothing about employee automations when there are none", () => {
    render(
      <DeletePersonaModal
        persona={{ ...persona, employee_automation_count: 0 } as PersonaListItem}
        onClose={vi.fn()}
        onDeleted={vi.fn()}
      />,
      { wrapper: AdminAuthWrapper }
    );
    expect(screen.queryByTestId("delete-persona-employee-automations")).not.toBeInTheDocument();
  });

  it("calls onDeleted on a successful delete", async () => {
    const user = userEvent.setup();
    fetchStub.mockResolvedValueOnce(jsonResponse(null, 200));
    const onDeleted = vi.fn();
    render(<DeletePersonaModal persona={persona} onClose={vi.fn()} onDeleted={onDeleted} />, {
      wrapper: AdminAuthWrapper,
    });

    await user.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(onDeleted).toHaveBeenCalledTimes(1));
  });
});
