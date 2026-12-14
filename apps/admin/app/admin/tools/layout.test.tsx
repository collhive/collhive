/**
 * Sociable test for the Tools section tab strip: MCP servers |
 * Environments | Services | Built-in, each a real route. Only next/navigation's usePathname is
 * mocked; `Link`, `TABS` and the active-state rule run for real. (The single
 * "Tools" nav item's coverage is in AdminShell.test.tsx.)
 */
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mockUsePathname = vi.fn();
vi.mock("next/navigation", () => ({
  usePathname: () => mockUsePathname(),
}));

import ToolsLayout from "./layout";

function renderLayout(pathname: string) {
  mockUsePathname.mockReturnValue(pathname);
  return render(
    <ToolsLayout>
      <div data-testid="tab-content">content</div>
    </ToolsLayout>
  );
}

beforeEach(() => mockUsePathname.mockReset());

describe("ToolsLayout — tab strip", () => {
  it("renders exactly the four tabs with their routes, and the children", () => {
    renderLayout("/admin/tools/mcp-servers");
    expect(screen.getByRole("link", { name: "MCP servers" })).toHaveAttribute(
      "href",
      "/admin/tools/mcp-servers"
    );
    expect(screen.getByRole("link", { name: "Environments" })).toHaveAttribute(
      "href",
      "/admin/tools/environments"
    );
    expect(screen.getByRole("link", { name: "Services" })).toHaveAttribute(
      "href",
      "/admin/tools/services"
    );
    expect(screen.getByRole("link", { name: "Built-in" })).toHaveAttribute(
      "href",
      "/admin/tools/built-in"
    );
    expect(screen.getAllByRole("link")).toHaveLength(4);
    expect(screen.getByTestId("tab-content")).toBeInTheDocument();
  });

  it.each([
    ["/admin/tools/mcp-servers", "MCP servers"],
    ["/admin/tools/mcp-servers/new", "MCP servers"],
    ["/admin/tools/mcp-servers/local/abc/edit", "MCP servers"],
    ["/admin/tools/environments", "Environments"],
    ["/admin/tools/environments/new", "Environments"],
    ["/admin/tools/environments/env-1", "Environments"],
    ["/admin/tools/environments/sandboxes", "Environments"],
    ["/admin/tools/services", "Services"],
    ["/admin/tools/services/new", "Services"],
    ["/admin/tools/services/svc-1", "Services"],
    ["/admin/tools/built-in", "Built-in"],
  ])("on %s the %s tab is current", (pathname, active) => {
    renderLayout(pathname);
    const current = screen.getAllByRole("link").filter((l) => l.getAttribute("aria-current"));
    expect(current.map((l) => l.textContent)).toEqual([active]);
  });
});
