/**
 * Sociable tests for the block-create route page (replaces
 * the earlier master-detail rail's inline "new" panel). `BlockForm` itself is
 * unchanged and already has its own thorough test file; this file covers
 * only the page-level chrome this route now owns (breadcrumb, navigation).
 */

import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import BlockNewPage from "./page";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: routerPush }) }));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <BlockNewPage />
    </Wrapper>
  );
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
  fetchStub.mockImplementation(() => Promise.resolve(jsonResponse([])));
});

describe("BlockNewPage", () => {
  it("shows the 'New block' breadcrumb and heading", async () => {
    renderPage();
    expect((await screen.findAllByText("New block")).length).toBeGreaterThan(0);
    expect(screen.getByText(/Automations/)).toBeTruthy();
  });

  it("Cancel navigates back to the blocks list", async () => {
    renderPage();
    await userEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    expect(routerPush).toHaveBeenCalledWith("/admin/automations/blocks");
  });

  it("navigates to the edit route for the newly created block on save", async () => {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      if (typeof url === "string" && url.includes("/api/admin/skills")) {
        return Promise.resolve(jsonResponse([]));
      }
      if (
        typeof url === "string" &&
        url.includes("/api/admin/automation-blocks") &&
        method === "POST"
      ) {
        return Promise.resolve(
          jsonResponse(
            {
              id: "new-block-1",
              kind: "action",
              subtype: "ai_step",
              display_name: "New Block",
              description: null,
              config: {},
              parameter_schema: {},
              max_autonomy: "read_only",
              caps: {},
              enabled: true,
              source: "free_prompt",
              source_skill_id: null,
              used_in: 0,
              used_in_names: [],
              created_at: "2026-07-01T00:00:00Z",
              updated_at: "2026-07-01T00:00:00Z",
            },
            201
          )
        );
      }
      return Promise.resolve(jsonResponse({}));
    });

    renderPage();
    await userEvent.type(await screen.findByLabelText(/Display Name/i), "New Block");
    await userEvent.click(screen.getByText("Free prompt"));
    await userEvent.click(screen.getByRole("button", { name: "Save block" }));

    await vi.waitFor(() =>
      expect(routerPush).toHaveBeenCalledWith("/admin/automations/blocks/new-block-1/edit")
    );
  });
});
