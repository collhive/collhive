/**
 * Sociable tests for CollapsibleSection.
 *
 * The cluster under test: CollapsibleSection (pure presentational — no external seams).
 * No mocks needed: the component renders entirely from props with no outbound IO.
 *
 * Behaviour verified:
 *   1. When isExpanded=true, children are rendered.
 *   2. When isExpanded=false, children are hidden.
 *   3. Clicking the toggle button calls onToggle.
 *   4. aria-expanded reflects the expanded state.
 *   5. The label and count are rendered in the header.
 *   6. headerRight content is rendered.
 */

import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { CollapsibleSection } from "./CollapsibleSection";

function renderSection({
  label = "Test Section",
  count,
  isExpanded = true,
  onToggle = vi.fn(),
  headerRight,
  children = <div>Child content</div>,
}: {
  label?: string;
  count?: number;
  isExpanded?: boolean;
  onToggle?: () => void;
  headerRight?: React.ReactNode;
  children?: React.ReactNode;
} = {}) {
  return render(
    <CollapsibleSection
      label={label}
      count={count}
      isExpanded={isExpanded}
      onToggle={onToggle}
      headerRight={headerRight}
    >
      {children}
    </CollapsibleSection>
  );
}

describe("CollapsibleSection — expanded", () => {
  it("renders children when isExpanded=true", () => {
    renderSection({ isExpanded: true });
    expect(screen.getByText("Child content")).toBeInTheDocument();
  });

  it("toggle button has aria-expanded=true when expanded", () => {
    renderSection({ isExpanded: true });
    const btn = screen.getByRole("button", { name: /collapse section/i });
    expect(btn).toHaveAttribute("aria-expanded", "true");
  });
});

describe("CollapsibleSection — collapsed", () => {
  it("hides children when isExpanded=false", () => {
    renderSection({ isExpanded: false });
    expect(screen.queryByText("Child content")).not.toBeInTheDocument();
  });

  it("toggle button has aria-expanded=false when collapsed", () => {
    renderSection({ isExpanded: false });
    const btn = screen.getByRole("button", { name: /expand section/i });
    expect(btn).toHaveAttribute("aria-expanded", "false");
  });
});

describe("CollapsibleSection — header", () => {
  it("renders the label", () => {
    renderSection({ label: "My Label" });
    expect(screen.getByText("My Label")).toBeInTheDocument();
  });

  it("renders count in parentheses when provided", () => {
    renderSection({ label: "Section", count: 5 });
    // count is rendered as "(5)" in a span inside the label span
    expect(screen.getByText("(5)")).toBeInTheDocument();
  });

  it("does not render count when not provided", () => {
    renderSection({ label: "Section" });
    expect(screen.queryByText(/\(\d+\)/)).not.toBeInTheDocument();
  });

  it("renders headerRight content", () => {
    renderSection({ headerRight: <span>Action</span> });
    expect(screen.getByText("Action")).toBeInTheDocument();
  });
});

describe("CollapsibleSection — toggle", () => {
  it("calls onToggle when the button is clicked", () => {
    const onToggle = vi.fn();
    renderSection({ onToggle });
    fireEvent.click(screen.getByRole("button", { name: /collapse section|expand section/i }));
    expect(onToggle).toHaveBeenCalledOnce();
  });
});
