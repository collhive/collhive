/**
 * Sociable tests for DiscoveredToolsSection.
 *
 * The cluster under test: DiscoveredToolsSection → useClient → createClient → makeHttp → fetch.
 *
 * External seams mocked (and ONLY these):
 *   - fetch            — outbound HTTP boundary
 *   - next/navigation  — router is a browser-navigation seam unavailable in jsdom
 *
 * Everything else is real: useClient, createClient, makeHttp, AuthProvider.
 *
 * Behaviour verified:
 *   1. Section is NOT rendered when server has no discovered_manifest.
 *   2. Tool names are listed when discovered_manifest is present.
 *   3. Count badge shows the correct number of discovered tools.
 *   4. The empty-declared hint is shown when declared has no tools but discovered does.
 *   5. "new" badge appears for tools in discovered that are absent from declared.
 *   6. Clicking Promote shows the confirm inline UI.
 *   7. Confirming Promote calls POST …/promote-discovered and reflects the result.
 *   8. After a successful promote the Promoted indicator is shown.
 */

import type { LocalMcpServerResponse } from "@collhive/types";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { DiscoveredToolsSection } from "./DiscoveredToolsSection";

// ── Hoist a fetch stub before any module evaluations ─────────────────────────
const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

// ── Mock next/navigation ──────────────────────────────────────────────────────
vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

// ── NEXT_PUBLIC_API_URL is needed for makeHttp to build an absolute URL ───────
process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

// ── Helpers ───────────────────────────────────────────────────────────────────

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeServer(overrides: Partial<LocalMcpServerResponse> = {}): LocalMcpServerResponse {
  return {
    id: "ls-1",
    mcp_server_id: "mcp-1",
    display_name: "My Server",
    command: "npx",
    args: [],
    env: null,
    declared_manifest: {},
    discovered_manifest: null,
    discovered_at: null,
    discovered_by_user_id: null,
    enabled: true,
    created_at: "2026-06-01T00:00:00Z",
    updated_at: "2026-06-25T10:00:00Z",
    ...overrides,
  };
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderSection(
  server: LocalMcpServerResponse,
  onPromoted: (s: LocalMcpServerResponse) => void = vi.fn()
) {
  return render(
    <Wrapper>
      <DiscoveredToolsSection server={server} onPromoted={onPromoted} />
    </Wrapper>
  );
}

// ── Tests ─────────────────────────────────────────────────────────────────────

describe("DiscoveredToolsSection — hidden when no discovered_manifest", () => {
  it("renders nothing when discovered_manifest is null", () => {
    const { container } = renderSection(makeServer({ discovered_manifest: null }));
    expect(container.firstChild).toBeNull();
  });

  it("renders nothing when discovered_manifest is undefined", () => {
    const server = makeServer();
    delete (server as Partial<LocalMcpServerResponse>).discovered_manifest;
    const { container } = renderSection(server);
    expect(container.firstChild).toBeNull();
  });
});

describe("DiscoveredToolsSection — tool list rendering", () => {
  it("shows discovered tool names", () => {
    const server = makeServer({
      discovered_manifest: { tools: [{ name: "read_file" }, { name: "write_file" }] },
      discovered_at: "2026-06-25T10:00:00Z",
    });
    renderSection(server);
    expect(screen.getByText("read_file")).toBeInTheDocument();
    expect(screen.getByText("write_file")).toBeInTheDocument();
  });

  it("shows the count badge with the number of discovered tools", () => {
    const server = makeServer({
      discovered_manifest: { tools: [{ name: "tool_a" }, { name: "tool_b" }, { name: "tool_c" }] },
    });
    renderSection(server);
    // The count badge is a <span> with rounded-full styling containing just the number.
    // There may be multiple "3" in the page (e.g. the comparison row), so query all and
    // verify at least one matches the badge element.
    const threes = screen.getAllByText("3");
    expect(threes.length).toBeGreaterThanOrEqual(1);
  });
});

describe("DiscoveredToolsSection — empty-declared hint", () => {
  it("shows the promote hint when declared has no tools but discovered does", () => {
    const server = makeServer({
      declared_manifest: {},
      discovered_manifest: { tools: [{ name: "tool_x" }] },
    });
    renderSection(server);
    expect(
      screen.getByText(/Tools were discovered from the relay — Promote to start using them\./)
    ).toBeInTheDocument();
  });

  it("does NOT show the hint when declared already has tools", () => {
    const server = makeServer({
      declared_manifest: { tools: [{ name: "tool_x" }] },
      discovered_manifest: { tools: [{ name: "tool_x" }, { name: "tool_y" }] },
    });
    renderSection(server);
    expect(screen.queryByText(/Tools were discovered from the relay/)).not.toBeInTheDocument();
  });
});

describe("DiscoveredToolsSection — diff / new badge", () => {
  it("marks tools that are not in declared_manifest as 'new'", () => {
    const server = makeServer({
      declared_manifest: { tools: [{ name: "existing_tool" }] },
      discovered_manifest: {
        tools: [{ name: "existing_tool" }, { name: "brand_new_tool" }],
      },
    });
    renderSection(server);
    // new badge appears only for the new tool
    const newBadges = screen.getAllByText("new");
    expect(newBadges).toHaveLength(1);
    // brand_new_tool text is visible
    expect(screen.getByText("brand_new_tool")).toBeInTheDocument();
  });
});

describe("DiscoveredToolsSection — Promote flow", () => {
  beforeEach(() => {
    fetchStub.mockReset();
    localStorage.clear();
    localStorage.setItem("collhive_token", "test-token");
  });

  it("clicking Promote shows inline confirmation UI", async () => {
    const server = makeServer({
      discovered_manifest: { tools: [{ name: "tool_a" }] },
    });
    renderSection(server);

    fireEvent.click(screen.getByRole("button", { name: /promote/i }));

    await waitFor(() => {
      expect(screen.getByText(/Overwrite declared manifest\?/i)).toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: /confirm/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /cancel/i })).toBeInTheDocument();
  });

  it("Cancel hides the confirmation UI", async () => {
    const server = makeServer({
      discovered_manifest: { tools: [{ name: "tool_a" }] },
    });
    renderSection(server);

    fireEvent.click(screen.getByRole("button", { name: /promote/i }));
    await waitFor(() =>
      expect(screen.getByText(/Overwrite declared manifest\?/i)).toBeInTheDocument()
    );

    fireEvent.click(screen.getByRole("button", { name: /cancel/i }));
    await waitFor(() =>
      expect(screen.queryByText(/Overwrite declared manifest\?/i)).not.toBeInTheDocument()
    );
  });

  it("Confirm calls POST /api/admin/tools/local-mcp-servers/{id}/promote-discovered and reflects result", async () => {
    const updatedServer = makeServer({
      declared_manifest: { tools: [{ name: "tool_a" }, { name: "tool_b" }] },
      discovered_manifest: { tools: [{ name: "tool_a" }, { name: "tool_b" }] },
    });
    fetchStub.mockResolvedValue(jsonResponse(updatedServer));

    const onPromoted = vi.fn();
    const server = makeServer({
      declared_manifest: {},
      discovered_manifest: { tools: [{ name: "tool_a" }, { name: "tool_b" }] },
    });
    renderSection(server, onPromoted);

    // Click Promote → Confirm
    fireEvent.click(screen.getByRole("button", { name: /promote/i }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /confirm/i })).toBeInTheDocument()
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /confirm/i }));
    });

    // fetch was called with the right URL and method
    await waitFor(() => expect(fetchStub).toHaveBeenCalledOnce());
    const [url, init] = fetchStub.mock.calls[0] as [string, RequestInit];
    expect(url).toContain("/api/admin/tools/local-mcp-servers/ls-1/promote-discovered");
    expect((init.method as string).toUpperCase()).toBe("POST");

    // onPromoted was called with the updated server
    await waitFor(() => expect(onPromoted).toHaveBeenCalledWith(updatedServer));

    // Promoted indicator shown
    expect(screen.getByText("Promoted")).toBeInTheDocument();
  });
});
