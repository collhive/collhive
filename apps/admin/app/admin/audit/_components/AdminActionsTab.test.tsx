import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { AdminActionsTab } from "./AdminActionsTab";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
  usePathname: () => "/admin/audit",
  useSearchParams: () => new URLSearchParams(),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const base = {
  prompt: null,
  draft_payload: null,
  agent_actions: null,
  tables_written: ["services"],
  status: "confirmed",
  resolution: null,
};

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.setItem("collhive_token", "t");
});

describe("AdminActionsTab - the system's own rows", () => {
  it("shows an automatic publish as CollHive (automatic), with no admin behind it", async () => {
    fetchStub.mockImplementation(
      async () =>
        new Response(
          JSON.stringify([
            {
              ...base,
              id: "a-1",
              timestamp: "2026-10-31T09:00:00Z",
              admin_user_id: null,
              admin_user_email: null,
              admin_user_display_name: "CollHive (automatic)",
              automatic: true,
              action_type: "service_published",
            },
            {
              ...base,
              id: "a-2",
              timestamp: "2026-10-31T08:00:00Z",
              admin_user_id: "11111111-2222-3333-4444-555555555555",
              admin_user_email: "ada@example.test",
              admin_user_display_name: "Ada Admin",
              automatic: false,
              action_type: "service_published",
            },
          ]),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
    );
    render(
      <AuthProvider>
        <AdminActionsTab />
      </AuthProvider>
    );
    expect(await screen.findByText("CollHive (automatic)")).toBeInTheDocument();
    expect(screen.getByText("Ada Admin")).toBeInTheDocument();
    // A system row has no id to abbreviate.
    expect(screen.queryByText("null…")).not.toBeInTheDocument();
  });
});
