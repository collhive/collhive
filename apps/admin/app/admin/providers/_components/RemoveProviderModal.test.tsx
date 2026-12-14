/**
 * Thin test for RemoveProviderModal on top of the shared ConfirmModal
 * — the dual-state (confirm ⇄ blockers) shape expressed via
 * custom-footer mode, deferred out of an earlier batch onto this change.
 * ConfirmModal's own Escape/focus-trap/focus-restore behavior is covered
 * by its own test in packages/chat-ui.
 */
import type { ProviderDeleteBlockers, ProviderResponse } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AdminAuthWrapper, jsonResponse } from "@/test-support/adminModalTest";
import { RemoveProviderModal } from "./RemoveProviderModal";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

/** URL-routed fake backend: the delete-impact dry run answers
 * `impact`; the DELETE answers whatever `onDelete` returns. */
function routeFetch(onDelete: () => Response, impact: unknown = { removed_from_chains: [] }) {
  fetchStub.mockImplementation(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/delete-impact")) return jsonResponse(impact);
    if ((init?.method ?? "GET").toUpperCase() === "DELETE") return onDelete();
    return jsonResponse({});
  });
}

const PROVIDER: ProviderResponse = { id: "prov-1", name: "Anthropic" } as ProviderResponse;

describe("RemoveProviderModal", () => {
  beforeEach(() => {
    fetchStub.mockReset();
    routeFetch(() => new Response(null, { status: 204 }));
  });

  it("renders the confirm state naming the provider, and Cancel calls onClose", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<RemoveProviderModal provider={PROVIDER} onClose={onClose} onRemoved={vi.fn()} />, {
      wrapper: AdminAuthWrapper,
    });

    expect(screen.getByRole("dialog")).toHaveAccessibleName(/Remove provider/);
    expect(screen.getByText("Anthropic")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("removes the provider and calls onRemoved", async () => {
    const user = userEvent.setup();
    routeFetch(() => new Response(null, { status: 204 }));
    const onRemoved = vi.fn();
    render(<RemoveProviderModal provider={PROVIDER} onClose={vi.fn()} onRemoved={onRemoved} />, {
      wrapper: AdminAuthWrapper,
    });

    await user.click(screen.getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(onRemoved).toHaveBeenCalledTimes(1));
  });

  it("a 409 switches to the blockers list, replacing the confirm buttons with a single Close", async () => {
    const user = userEvent.setup();
    const blockers: ProviderDeleteBlockers = {
      audit_history: false,
      system_assignments: [],
      persona_assignments: [],
      skill_assignments: [{ id: "s1", name: "Send Invoice" }],
    };
    routeFetch(() => jsonResponse({ detail: blockers }, 409));
    const onClose = vi.fn();
    render(<RemoveProviderModal provider={PROVIDER} onClose={onClose} onRemoved={vi.fn()} />, {
      wrapper: AdminAuthWrapper,
    });

    await user.click(screen.getByRole("button", { name: "Remove" }));

    expect(
      await screen.findByText("Cannot remove — take it out of these model lists first:")
    ).toBeInTheDocument();
    expect(screen.getByText(/Send Invoice/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();

    const closeButtons = screen.getAllByRole("button", { name: "Close" });
    await user.click(closeButtons[closeButtons.length - 1]);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("asks the server for the provider's chain impact and shows it", async () => {
    routeFetch(() => new Response(null, { status: 204 }), {
      removed_from_chains: [{ id: "c1", name: "EU only", left_empty: false }],
    });
    render(<RemoveProviderModal provider={PROVIDER} onClose={vi.fn()} onRemoved={vi.fn()} />, {
      wrapper: AdminAuthWrapper,
    });
    expect(await screen.findByTestId("chain-impact-note")).toHaveTextContent(
      "It will also be removed from the chain EU only."
    );
    expect(fetchStub.mock.calls.map((c) => String(c[0]))).toContain(
      "http://localhost:8000/api/admin/providers/prov-1/delete-impact"
    );
  });
});
