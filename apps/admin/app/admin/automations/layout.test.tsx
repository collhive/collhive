/**
 * Sociable test for the Automations section tab strip.
 *
 * External seam mocked: next/navigation's usePathname — the App Router
 * pathname hook has no meaning outside a real Next.js router; everything
 * else (the real `Link`, the real `TABS` map, the real active-state
 * computation) runs for real.
 *
 * This exists because nothing else in the suite can catch a broken tab
 * href: the backend `ADMIN_PAGE_ROUTES` gate reads that Python dict, not
 * this file's `TABS` array; Next's `typedRoutes` is off, so a typo'd
 * `href` type-checks fine; and `lint:components`/biome are structural
 * only. A live build of `/admin/automations/workflow` (missing the final
 * "s") 404s with zero admin chrome — the exact strand-outside-the-layout
 * failure the redirects in next.config.ts exist to prevent for retired
 * routes, and this test exists to prevent for a still-live one.
 */

import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mockUsePathname = vi.fn();
vi.mock("next/navigation", () => ({
  usePathname: () => mockUsePathname(),
}));

import AutomationsLayout from "./layout";

function renderLayout(pathname: string) {
  mockUsePathname.mockReturnValue(pathname);
  return render(
    <AutomationsLayout>
      <div data-testid="tab-content">content</div>
    </AutomationsLayout>
  );
}

beforeEach(() => {
  mockUsePathname.mockReset();
});

describe("AutomationsLayout — tab strip", () => {
  it("renders exactly three tabs with the correct hrefs", () => {
    renderLayout("/admin/automations/skills");

    const skills = screen.getByRole("link", { name: "Skills" });
    const blocks = screen.getByRole("link", { name: "Blocks" });
    const automations = screen.getByRole("link", { name: "Automations" });

    expect(skills).toHaveAttribute("href", "/admin/automations/skills");
    expect(blocks).toHaveAttribute("href", "/admin/automations/blocks");
    expect(automations).toHaveAttribute("href", "/admin/automations/workflows");
    expect(screen.getAllByRole("link")).toHaveLength(3);
  });

  it("renders the children passed to it", () => {
    renderLayout("/admin/automations/skills");
    expect(screen.getByTestId("tab-content")).toBeInTheDocument();
  });

  it("marks the Skills tab active (gold text, gold underline) on /admin/automations/skills", () => {
    renderLayout("/admin/automations/skills");

    const skills = screen.getByRole("link", { name: "Skills" });
    expect(skills).toHaveStyle({ color: "var(--color-accent-text)", fontWeight: "600" });
    expect(skills.style.borderBottom).toContain("var(--color-warm-authority)");

    const blocks = screen.getByRole("link", { name: "Blocks" });
    expect(blocks).toHaveStyle({ color: "var(--color-text-secondary)", fontWeight: "400" });
    expect(blocks.style.borderBottom).toBe("2px solid transparent");
  });

  it("marks the Blocks tab active on /admin/automations/blocks", () => {
    renderLayout("/admin/automations/blocks");

    expect(screen.getByRole("link", { name: "Blocks" })).toHaveStyle({
      color: "var(--color-accent-text)",
    });
    expect(screen.getByRole("link", { name: "Skills" })).toHaveStyle({
      color: "var(--color-text-secondary)",
    });
    expect(screen.getByRole("link", { name: "Automations" })).toHaveStyle({
      color: "var(--color-text-secondary)",
    });
  });

  it("marks the Automations tab active on /admin/automations/workflows", () => {
    renderLayout("/admin/automations/workflows");

    expect(screen.getByRole("link", { name: "Automations" })).toHaveStyle({
      color: "var(--color-accent-text)",
    });
    expect(screen.getByRole("link", { name: "Skills" })).toHaveStyle({
      color: "var(--color-text-secondary)",
    });
    expect(screen.getByRole("link", { name: "Blocks" })).toHaveStyle({
      color: "var(--color-text-secondary)",
    });
  });

  it("marks no tab active on the bare (redirect-only) /admin/automations", () => {
    renderLayout("/admin/automations");

    for (const name of ["Skills", "Blocks", "Automations"]) {
      expect(screen.getByRole("link", { name })).toHaveStyle({
        color: "var(--color-text-secondary)",
      });
    }
  });
});
