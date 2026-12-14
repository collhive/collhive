/**
 * Sociable test for the Providers section tab strip:
 * Providers | Chains, each a real route.
 *
 * External seam mocked: next/navigation's usePathname. The real `Link`,
 * `TABS` and active-state computation run for real — a typo'd href
 * type-checks fine and would 404 outside the admin chrome.
 */
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mockUsePathname = vi.fn();
vi.mock("next/navigation", () => ({
  usePathname: () => mockUsePathname(),
}));

import ProvidersLayout from "./layout";

function renderLayout(pathname: string) {
  mockUsePathname.mockReturnValue(pathname);
  return render(
    <ProvidersLayout>
      <div data-testid="tab-content">content</div>
    </ProvidersLayout>
  );
}

beforeEach(() => mockUsePathname.mockReset());

describe("ProvidersLayout — tab strip", () => {
  it("renders the two tabs with their routes, and the children", () => {
    renderLayout("/admin/providers");
    expect(screen.getByRole("link", { name: "Providers" })).toHaveAttribute(
      "href",
      "/admin/providers"
    );
    expect(screen.getByRole("link", { name: "Chains" })).toHaveAttribute(
      "href",
      "/admin/providers/chains"
    );
    expect(screen.getAllByRole("link")).toHaveLength(2);
    expect(screen.getByTestId("tab-content")).toBeInTheDocument();
  });

  it.each([
    ["/admin/providers", "Providers"],
    ["/admin/providers/new", "Providers"],
    ["/admin/providers/chains", "Chains"],
  ])("on %s the %s tab is current", (pathname, active) => {
    renderLayout(pathname);
    for (const name of ["Providers", "Chains"]) {
      const link = screen.getByRole("link", { name });
      if (name === active) expect(link).toHaveAttribute("aria-current", "page");
      else expect(link).not.toHaveAttribute("aria-current");
    }
  });
});
