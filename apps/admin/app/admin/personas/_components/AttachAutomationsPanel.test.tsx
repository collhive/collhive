/**
 * The attach-automations panel's help line: the persona ↔ blueprint link governs who can see and enable the
 * blueprint, and the panel says so above the catalogue.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AdminAuthWrapper, jsonResponse } from "@/test-support/adminModalTest";
import { AttachAutomationsPanel } from "./AttachAutomationsPanel";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

describe("AttachAutomationsPanel", () => {
  beforeEach(() => {
    fetchStub.mockReset();
    fetchStub.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input instanceof Request ? input.url : input);
      if (url.includes("/api/admin/automation-blueprints")) {
        return jsonResponse([
          {
            id: "bp-1",
            display_name: "Weekly digest",
            published: true,
            instance_count: 0,
            created_at: "2026-09-28T00:00:00Z",
            updated_at: "2026-09-28T00:00:00Z",
          },
        ]);
      }
      if (url.includes("/api/admin/personas/p-1")) {
        return jsonResponse({ id: "p-1", name: "Finance", automations: [] });
      }
      return jsonResponse({ detail: `unmocked ${url}` }, 404);
    });
  });

  it("says the link governs who can see and enable the automation", async () => {
    render(
      <AttachAutomationsPanel
        personaId="p-1"
        onAttached={vi.fn()}
        onChanged={vi.fn()}
        onCancel={vi.fn()}
      />,
      { wrapper: AdminAuthWrapper }
    );

    const help = screen.getByTestId("attach-automations-help");
    expect(help).toHaveTextContent(
      "Employees connected to this persona can see and enable the automations it offers — no one else can."
    );
    expect(help).toHaveTextContent("it stops running until another of their personas offers it.");
    // The catalogue still loads beneath it.
    expect(await screen.findByText("Weekly digest")).toBeInTheDocument();
  });

  it("shows the server's 422 sentence inline when the persona lacks a step's skill", async () => {
    const refusal =
      "Step 2 ('Check invoices') runs the skill 'Invoice Check', which the persona 'Finance' does not offer.";
    const onAttached = vi.fn();
    fetchStub.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input instanceof Request ? input.url : input);
      if (url.includes("/api/admin/personas/p-1/automations/bp-1") && init?.method === "POST") {
        return jsonResponse({ detail: refusal }, 422);
      }
      if (url.includes("/api/admin/automation-blueprints")) {
        return jsonResponse([
          {
            id: "bp-1",
            display_name: "Weekly digest",
            published: true,
            instance_count: 0,
            created_at: "2026-09-28T00:00:00Z",
            updated_at: "2026-09-28T00:00:00Z",
          },
        ]);
      }
      if (url.includes("/api/admin/personas/p-1")) {
        return jsonResponse({ id: "p-1", name: "Finance", automations: [] });
      }
      return jsonResponse({ detail: `unmocked ${url}` }, 404);
    });
    render(
      <AttachAutomationsPanel
        personaId="p-1"
        onAttached={onAttached}
        onChanged={vi.fn()}
        onCancel={vi.fn()}
      />,
      { wrapper: AdminAuthWrapper }
    );
    const user = userEvent.setup();
    await user.click(await screen.findByText("Weekly digest"));
    await user.click(screen.getByRole("button", { name: /Attach 1 blueprint/ }));
    expect(await screen.findByTestId("attach-automations-error")).toHaveTextContent(refusal);
    expect(screen.getByTestId("attach-automations-error")).not.toHaveTextContent("API error");
    expect(onAttached).not.toHaveBeenCalled();
  });
});
