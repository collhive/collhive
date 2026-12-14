/**
 * Sociable tests for the block-edit route page (replaces
 * the earlier master-detail rail's inline "edit" panel). `BlockForm` has its
 * own thorough test file; this file covers only the page-level chrome
 * this route owns (breadcrumb, Delete button + confirm, not-found,
 * navigation) — see the "Cancel navigates back" test below for the one
 * place `BlockForm`'s `StickySaveBar` adoption reaches into it.
 */

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import BlockEditPage from "./page";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
  useParams: () => ({ id: "block-1" }),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeBlock(overrides: Record<string, unknown> = {}) {
  return {
    id: "block-1",
    kind: "action",
    subtype: "ai_step",
    display_name: "My AI Step",
    description: "Does AI things",
    config: { prompt_template: "hi" },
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
    ...overrides,
  };
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <BlockEditPage />
    </Wrapper>
  );
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

function routeFetch(opts: { list: ReturnType<typeof makeBlock>[]; onDelete?: () => Response }) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (typeof url === "string" && url.includes("/api/admin/skills")) {
      return Promise.resolve(jsonResponse([]));
    }
    if (typeof url === "string" && url.includes("/api/admin/automation-blocks")) {
      if (method === "GET") return Promise.resolve(jsonResponse(opts.list));
      if (method === "DELETE")
        return Promise.resolve(
          opts.onDelete ? opts.onDelete() : new Response(null, { status: 204 })
        );
    }
    return Promise.resolve(jsonResponse({}));
  });
}

describe("BlockEditPage", () => {
  it("shows the block's name in the breadcrumb and heading", async () => {
    routeFetch({ list: [makeBlock()] });
    renderPage();
    expect((await screen.findAllByText("My AI Step")).length).toBeGreaterThan(0);
  });

  it("shows a not-found message for an unknown id", async () => {
    routeFetch({ list: [] });
    renderPage();
    expect(await screen.findByText(/could not be found/i)).toBeTruthy();
  });

  it("Delete opens the unchanged ConfirmModal, and deleting navigates back to the list", async () => {
    routeFetch({ list: [makeBlock()] });
    renderPage();
    await screen.findAllByText("My AI Step");

    await userEvent.click(screen.getByRole("button", { name: /^Delete$/i }));
    const confirmButtons = await screen.findAllByRole("button", { name: /delete/i });
    await userEvent.click(confirmButtons[confirmButtons.length - 1]);

    await waitFor(() => expect(routerPush).toHaveBeenCalledWith("/admin/automations/blocks"));
  });

  it("Cancel navigates back to the blocks list, even with zero edits", async () => {
    routeFetch({ list: [makeBlock()] });
    renderPage();
    await screen.findAllByText("My AI Step");
    // This Cancel
    // navigates away rather than reverting a draft, so it passes
    // StickySaveBar's `cancelAlwaysEnabled` and stays enabled on a
    // completely untouched page — no edit needed first.
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(routerPush).toHaveBeenCalledWith("/admin/automations/blocks");
  });
});
