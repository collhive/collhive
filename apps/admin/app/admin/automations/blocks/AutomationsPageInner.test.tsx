/**
 * Sociable tests for AutomationsPageInner — the Blocks library `DataTable`
 * (replaces the master-detail rail+inline-panel pair,
 * migrated further to its own route pages for create/edit).
 *
 * Cluster: AutomationsPageInner → useClient (real) → fetch (seam).
 * External seams mocked: fetch (URL-routed, not call-order), next/navigation.
 */

import type { BlockResponse } from "@collhive/types";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
import { AuthProvider } from "@/lib/auth";
import { AutomationsPageInner } from "./AutomationsPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const routerPush = vi.hoisted(() => vi.fn());
const router = vi.hoisted(() => ({ push: routerPush }));

vi.mock("next/navigation", () => ({
  useRouter: () => router,
  usePathname: () => "/admin/automations/blocks",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeBlock(overrides: Partial<BlockResponse> = {}): BlockResponse {
  return {
    id: "block-1",
    kind: "action",
    subtype: "ai_step",
    display_name: "My AI Step",
    description: "Does AI things",
    config: { prompt_template: "You are..." },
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
  } as BlockResponse;
}

const BLOCKS_URL = "/api/admin/automation-blocks";

function routeFetch(opts: { list?: BlockResponse[]; onDelete?: () => Response }) {
  const { list = [], onDelete } = opts;
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (typeof url === "string" && url.includes(BLOCKS_URL)) {
      if (method === "GET") return Promise.resolve(jsonResponse(list));
      if (method === "DELETE")
        return Promise.resolve(onDelete ? onDelete() : new Response(null, { status: 204 }));
    }
    return Promise.resolve(jsonResponse({}));
  });
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <AutomationsPageInner />
    </Wrapper>
  );
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  routerPush.mockReset();
  localStorage.clear();
});

function blocksGetCount(): number {
  return fetchStub.mock.calls.filter(
    ([url, init]: [string, RequestInit?]) =>
      typeof url === "string" &&
      url.includes(BLOCKS_URL) &&
      (init?.method ?? "GET").toUpperCase() === "GET"
  ).length;
}

describe("AutomationsPageInner — block list, on DataTable", () => {
  it("renders a block's display name, kind, status and used-in columns", async () => {
    routeFetch({ list: [makeBlock({ kind: "trigger", subtype: "scheduled", used_in: 3 })] });
    renderPage();
    expect(await screen.findByText("My AI Step")).toBeTruthy();
    expect(screen.getByText("Trigger")).toBeTruthy();
    expect(screen.getByText("enabled")).toBeTruthy();
    expect(screen.getByText("3 automations")).toBeTruthy();
  });

  it("shows the read-only chip on an ai_step row", async () => {
    routeFetch({ list: [makeBlock()] });
    renderPage();
    expect(await screen.findByText("read-only")).toBeTruthy();
  });

  it("does not show the read-only chip on a non-ai_step row", async () => {
    routeFetch({ list: [makeBlock({ kind: "trigger", subtype: "scheduled" })] });
    renderPage();
    await screen.findByText("My AI Step");
    expect(screen.queryByText("read-only")).toBeNull();
  });

  it("shows a disabled block's status pill", async () => {
    routeFetch({ list: [makeBlock({ enabled: false })] });
    renderPage();
    expect(await screen.findByText("disabled")).toBeTruthy();
  });

  it("shows an empty state when there are no blocks", async () => {
    routeFetch({ list: [] });
    renderPage();
    expect(await screen.findByText(/No blocks registered/i)).toBeTruthy();
  });

  it("carries a bare data-agent-id + tabIndex=-1 on the block's own focus target", async () => {
    routeFetch({ list: [makeBlock({ id: "abc-123" })] });
    renderPage();
    await screen.findByText("My AI Step");
    const el = document.querySelector('[data-agent-id="abc-123"]');
    expect(el).not.toBeNull();
    expect(el?.getAttribute("tabindex")).toBe("-1");
  });
});

describe("AutomationsPageInner — create/open navigate to routes", () => {
  it("'New block' pushes /admin/automations/blocks/new", async () => {
    routeFetch({ list: [] });
    renderPage();
    await screen.findByText(/No blocks registered/i);
    await userEvent.click(screen.getByText("New block"));
    expect(routerPush).toHaveBeenCalledWith("/admin/automations/blocks/new");
  });

  it("clicking a block opens /admin/automations/blocks/{id}/edit", async () => {
    routeFetch({ list: [makeBlock({ id: "block-9" })] });
    renderPage();
    await userEvent.click(await screen.findByText("My AI Step"));
    expect(routerPush).toHaveBeenCalledWith("/admin/automations/blocks/block-9/edit");
  });
});

describe("AutomationsPageInner — delete (ConfirmModal, unchanged)", () => {
  it("deletes a block via the kebab menu's confirm", async () => {
    routeFetch({ list: [makeBlock()] });
    renderPage();
    await screen.findByText("My AI Step");

    await userEvent.click(screen.getByRole("button", { name: /Actions for My AI Step/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /Delete/i }));
    await userEvent.click(screen.getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(screen.queryByText("My AI Step")).toBeNull());
  });

  it("shows the in-use error when delete returns 409", async () => {
    routeFetch({
      list: [makeBlock()],
      onDelete: () => jsonResponse({ detail: "Block is referenced by 1 automation step(s)" }, 409),
    });
    renderPage();
    await screen.findByText("My AI Step");

    await userEvent.click(screen.getByRole("button", { name: /Actions for My AI Step/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /Delete/i }));
    await userEvent.click(screen.getByRole("button", { name: "Delete" }));

    expect(await screen.findByText(/referenced by 1 automation step/i)).toBeTruthy();
  });
});

describe("AutomationsPageInner — agent navigation refresh", () => {
  it("reloads the list when the assistant navigates to this route", async () => {
    routeFetch({ list: [makeBlock()] });
    renderPage();
    await screen.findByText("My AI Step");
    await waitFor(() => expect(blocksGetCount()).toBeGreaterThanOrEqual(1));
    const before = blocksGetCount();

    routeFetch({
      list: [makeBlock(), makeBlock({ id: "block-2", display_name: "Freshly Added" })],
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/automations/blocks" } })
      );
    });

    expect(await screen.findByText("Freshly Added")).toBeTruthy();
    expect(blocksGetCount()).toBeGreaterThan(before);
  });

  it("ignores a navigation to a different route", async () => {
    routeFetch({ list: [makeBlock()] });
    renderPage();
    await screen.findByText("My AI Step");
    await waitFor(() => expect(blocksGetCount()).toBeGreaterThanOrEqual(1));
    await new Promise((r) => setTimeout(r, 30));
    const before = blocksGetCount();

    routeFetch({
      list: [makeBlock(), makeBlock({ id: "block-2", display_name: "Freshly Added" })],
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/automations/skills" } })
      );
    });

    await new Promise((r) => setTimeout(r, 20));
    expect(blocksGetCount()).toBe(before);
    expect(screen.queryByText("Freshly Added")).toBeNull();
  });
});
