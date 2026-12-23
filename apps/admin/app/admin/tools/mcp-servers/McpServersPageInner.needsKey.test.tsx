/**
 * A wrapper using one shared API key with none stored is named in the MCP servers
 * list ("Needs a key"), instead of silently calling without one; a wrapper with a key,
 * or with per-employee keys, is not.
 * Seams: fetch, next/navigation.
 */
import type { McpServerResponse } from "@collhive/types";
import { render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { McpServersPageInner } from "./McpServersPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  useSearchParams: () => ({ get: () => null }),
  usePathname: () => "/admin/tools/mcp-servers",
}));
process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function server(over: Partial<McpServerResponse>): McpServerResponse {
  return {
    id: "w-1",
    display_name: "Wrapper",
    base_url: "https://api.example.com",
    kind: "wrapper",
    auth_type: "static_api_key",
    enabled: true,
    manifest_refreshed_at: null,
    created_at: "2026-06-01T00:00:00Z",
    updated_at: "2026-06-25T10:00:00Z",
    ...over,
  } as McpServerResponse;
}

const ROWS = [
  server({ id: "w-1", display_name: "Keyless wrapper", needs_key: true }),
  server({ id: "w-2", display_name: "Keyed wrapper", has_static_api_key: true }),
  server({ id: "w-3", display_name: "Personal wrapper", credential_scope: "per_user" }),
];

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.setItem("collhive_token", "test-token");
  fetchStub.mockImplementation((url: string) =>
    Promise.resolve(
      new Response(JSON.stringify(url.endsWith("/api/admin/tools/mcp-servers") ? ROWS : []), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      })
    )
  );
});

describe("MCP servers list: wrappers that need a key", () => {
  it("flags only the shared-key wrapper that has no key", async () => {
    render(
      <AuthProvider>
        <McpServersPageInner />
      </AuthProvider>
    );
    const keyless = (await screen.findByText("Keyless wrapper")).closest("tr") as HTMLElement;

    expect(within(keyless).getByText("Needs a key")).toBeInTheDocument();
    for (const name of ["Keyed wrapper", "Personal wrapper"]) {
      const row = screen.getByText(name).closest("tr") as HTMLElement;
      expect(within(row).queryByText("Needs a key")).toBeNull();
      expect(within(row).getByText("API Key")).toBeInTheDocument();
    }
  });
});
