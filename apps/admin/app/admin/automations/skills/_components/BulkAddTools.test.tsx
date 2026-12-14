/**
 * Sociable test for BulkAddTools — "already added" is matched on mcp_tool
 * (scoped to the selected server), not the skill name.
 *
 * External seams mocked: fetch (URL-routed), next/navigation.
 */

import type { McpServerResponse } from "@collhive/types";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { BulkAddTools, skillToolKey } from "./BulkAddTools";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

// A stable router object is required: `useClient()` includes `router` itself
// (not just `push`) in its `useMemo` deps, so a factory that returns a fresh
// object on every call makes `client` a new reference every render — which
// sends BulkAddTools's `useEffect(..., [client])` into an infinite fetch loop.
const mockRouter = { push: vi.fn() };
vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => mockRouter),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown): Response {
  return new Response(JSON.stringify(data), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function makeServer(): McpServerResponse {
  return {
    id: "srv-1",
    name: "inventory",
    display_name: "Inventory",
    base_url: "https://mcp.example.com",
    kind: "native_mcp",
    auth_type: null,
    enabled: true,
    manifest_refreshed_at: null,
    created_at: "2026-06-01T00:00:00Z",
    updated_at: "2026-06-25T10:00:00Z",
  } as McpServerResponse;
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
  localStorage.setItem("collhive_token", "test-token");
  fetchStub.mockImplementation((url: string) => {
    if (/\/api\/admin\/tools\/mcp-servers\/srv-1\/tools$/.test(url)) {
      return Promise.resolve(jsonResponse([{ name: "list-accounts" }, { name: "create-account" }]));
    }
    if (/\/api\/admin\/tools\/mcp-servers$/.test(url)) {
      return Promise.resolve(jsonResponse([makeServer()]));
    }
    return Promise.resolve(jsonResponse({}));
  });
});

describe("BulkAddTools — already-added matches mcp_tool, not skill name", () => {
  it("flags a tool whose skill has a DIFFERENT name (matched via mcp_tool + server)", async () => {
    // A library skill exists bound to (srv-1, create-account) but under a
    // custom display name — so a name-based match would MISS it. The key is by mcp_tool.
    const existingSkillKeys = new Set([skillToolKey("srv-1", "create-account")]);

    render(
      <Wrapper>
        <BulkAddTools
          existingSkillKeys={existingSkillKeys}
          onCreated={() => {}}
          onCancel={() => {}}
        />
      </Wrapper>
    );

    // Pick the server → tools load.
    await waitFor(() => expect(screen.getByRole("combobox")).toBeInTheDocument());
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "srv-1" } });

    // create-account is already added (matched by mcp_tool) → labelled + disabled.
    const addedRow = await waitFor(() => {
      const el = screen.getByText("create-account").closest("label") as HTMLElement;
      expect(within(el).getByText(/already added/i)).toBeInTheDocument();
      return el;
    });
    expect(within(addedRow).getByRole("checkbox")).toBeDisabled();

    // list-accounts is NOT added → selectable (enabled, no "already added").
    const freeRow = screen.getByText("list-accounts").closest("label") as HTMLElement;
    expect(within(freeRow).queryByText(/already added/i)).toBeNull();
    expect(within(freeRow).getByRole("checkbox")).not.toBeDisabled();
  });

  it("does NOT flag a tool of the same name added under a DIFFERENT server", async () => {
    // Same tool name but bound to another server → must not be flagged here.
    const existingSkillKeys = new Set([skillToolKey("other-server", "create-account")]);

    render(
      <Wrapper>
        <BulkAddTools
          existingSkillKeys={existingSkillKeys}
          onCreated={() => {}}
          onCancel={() => {}}
        />
      </Wrapper>
    );

    await waitFor(() => expect(screen.getByRole("combobox")).toBeInTheDocument());
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "srv-1" } });

    const row = await waitFor(
      () => screen.getByText("create-account").closest("label") as HTMLElement
    );
    expect(within(row).queryByText(/already added/i)).toBeNull();
    expect(within(row).getByRole("checkbox")).not.toBeDisabled();
  });
});
