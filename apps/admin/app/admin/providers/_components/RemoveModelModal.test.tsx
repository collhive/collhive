/**
 * Thin test for RemoveModelModal on top of the shared ConfirmModal — the dual-state (confirm ⇄ blockers) shape expressed via
 * custom-footer mode, deferred out of the earlier batch onto this change.
 * ConfirmModal's own Escape/focus-trap/focus-restore behavior is covered
 * by its own test in packages/chat-ui.
 */
import type { ModelDeleteBlockers, ModelResponse } from "@collhive/types";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AdminAuthWrapper, jsonResponse } from "@/test-support/adminModalTest";
import { RemoveModelModal } from "./RemoveModelModal";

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

const MODEL: ModelResponse = { id: "model-1", display_name: "Claude Opus" } as ModelResponse;

describe("RemoveModelModal", () => {
  beforeEach(() => {
    fetchStub.mockReset();
    routeFetch(() => new Response(null, { status: 204 }));
  });

  it("renders the confirm state naming the model, and Cancel calls onClose", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(
      <RemoveModelModal model={MODEL} providerId="p1" onClose={onClose} onRemoved={vi.fn()} />,
      { wrapper: AdminAuthWrapper }
    );

    expect(screen.getByRole("dialog")).toHaveAccessibleName(/Remove model/);
    expect(screen.getByText("Claude Opus")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("removes the model and calls onRemoved", async () => {
    const user = userEvent.setup();
    routeFetch(() => new Response(null, { status: 204 }));
    const onRemoved = vi.fn();
    render(
      <RemoveModelModal model={MODEL} providerId="p1" onClose={vi.fn()} onRemoved={onRemoved} />,
      { wrapper: AdminAuthWrapper }
    );

    await user.click(screen.getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(onRemoved).toHaveBeenCalledWith("model-1"));
  });

  it("a 409 switches to the blockers list, replacing the confirm buttons with a single Close", async () => {
    const user = userEvent.setup();
    const blockers: ModelDeleteBlockers = {
      audit_history: true,
      system_assignments: ["supervisor", "guard"],
      persona_assignments: [
        { id: "g1", name: "Finance Ops" },
        { id: "g2", name: "Sales", via_chain: "EU only" },
      ],
      skill_assignments: [],
    };
    routeFetch(() => jsonResponse({ detail: blockers }, 409));
    const onClose = vi.fn();
    render(
      <RemoveModelModal model={MODEL} providerId="p1" onClose={onClose} onRemoved={vi.fn()} />,
      { wrapper: AdminAuthWrapper }
    );

    await user.click(screen.getByRole("button", { name: "Remove" }));

    expect(
      await screen.findByText("Cannot remove — take it out of these model lists first:")
    ).toBeInTheDocument();
    expect(screen.getByText(/Audit history/)).toBeInTheDocument();
    // The lists that hold the model — a system setting, a persona,
    // and a persona that holds it through a chain.
    expect(screen.getByText(/Supervisor, Guard/)).toBeInTheDocument();
    expect(
      screen.getByText(/Finance Ops, Sales \(through the chain EU only\)/)
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();

    // Two "Close" affordances now coexist (the header X from
    // `showCloseButton` and the footer's own text button) — both share
    // the accessible name "Close"; the footer one is the last in DOM order.
    const closeButtons = screen.getAllByRole("button", { name: "Close" });
    await user.click(closeButtons[closeButtons.length - 1]);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("shows the server's chain impact: which chains lose the model, which are left empty", async () => {
    routeFetch(() => new Response(null, { status: 204 }), {
      removed_from_chains: [
        { id: "c1", name: "EU only", left_empty: false },
        { id: "c2", name: "Solo", left_empty: true },
      ],
    });
    render(
      <RemoveModelModal model={MODEL} providerId="p1" onClose={vi.fn()} onRemoved={vi.fn()} />,
      { wrapper: AdminAuthWrapper }
    );
    expect(await screen.findByTestId("chain-impact-note")).toHaveTextContent(
      "It will also be removed from the chains EU only, Solo. Solo will be left with no models."
    );
    // A model a list holds cannot be removed: the lists are named
    // by the 409, not by a dry-run note.
    expect(screen.queryByTestId("backup-list-impact-note")).toBeNull();
    const urls = fetchStub.mock.calls.map((c) => String(c[0]));
    expect(urls).toContain(
      "http://localhost:8000/api/admin/providers/p1/models/model-1/delete-impact"
    );
  });

  it("says nothing about chains when the server reports none", async () => {
    render(
      <RemoveModelModal model={MODEL} providerId="p1" onClose={vi.fn()} onRemoved={vi.fn()} />,
      { wrapper: AdminAuthWrapper }
    );
    await waitFor(() => expect(fetchStub).toHaveBeenCalled());
    expect(screen.queryByTestId("chain-impact-note")).toBeNull();
  });

  it("Remove waits for the chain check: disabled with 'Checking chains…' until it settles", async () => {
    let answer: (r: Response) => void = () => {};
    fetchStub.mockImplementation((url: string) =>
      url.endsWith("/delete-impact")
        ? new Promise<Response>((resolve) => {
            answer = resolve;
          })
        : Promise.resolve(new Response(null, { status: 204 }))
    );
    render(
      <RemoveModelModal model={MODEL} providerId="p1" onClose={vi.fn()} onRemoved={vi.fn()} />,
      { wrapper: AdminAuthWrapper }
    );
    expect(await screen.findByTestId("chain-check-pending")).toHaveTextContent("Checking chains…");
    expect(screen.getByRole("button", { name: "Remove" })).toBeDisabled();
    answer(jsonResponse({ removed_from_chains: [] }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Remove" })).toBeEnabled());
    expect(screen.queryByTestId("chain-check-pending")).toBeNull();
  });

  it("a failed chain check says so and still allows the delete", async () => {
    const user = userEvent.setup();
    const onRemoved = vi.fn();
    fetchStub.mockImplementation(async (url: string) =>
      url.endsWith("/delete-impact")
        ? jsonResponse({ detail: "boom" }, 503)
        : new Response(null, { status: 204 })
    );
    render(
      <RemoveModelModal model={MODEL} providerId="p1" onClose={vi.fn()} onRemoved={onRemoved} />,
      { wrapper: AdminAuthWrapper }
    );
    expect(await screen.findByTestId("chain-check-failed")).toHaveTextContent(
      "Couldn’t check chains"
    );
    const remove = screen.getByRole("button", { name: "Remove" });
    expect(remove).toBeEnabled();
    await user.click(remove);
    await waitFor(() => expect(onRemoved).toHaveBeenCalledWith("model-1"));
  });
});
