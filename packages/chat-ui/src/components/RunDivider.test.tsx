/**
 * Tests for RunDivider — the run-boundary divider drawn in the
 * chat conversation. Pure presentational component (a Date formatter + JSX),
 * so a direct render test is appropriate.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import RunDivider from "./RunDivider";

describe("RunDivider", () => {
  it("formats a valid ISO timestamp as 'New run — <day> <mon> <HH:MM>'", () => {
    render(<RunDivider createdAt="2026-07-14T08:05:00Z" />);
    expect(screen.getByTestId("run-divider")).toHaveTextContent(
      /^New run — \d{2} \w{3} \d{2}:\d{2}$/
    );
  });

  it("falls back to a bare 'New run' label when createdAt is missing", () => {
    render(<RunDivider />);
    expect(screen.getByTestId("run-divider")).toHaveTextContent("New run");
  });

  it("falls back to a bare 'New run' label when createdAt is unparseable", () => {
    render(<RunDivider createdAt="not-a-date" />);
    expect(screen.getByTestId("run-divider")).toHaveTextContent("New run");
  });

  // ---------------------------------------------------------------------
  // "Branch into new conversation"
  // ---------------------------------------------------------------------

  it("renders no branch button when onBranch is not supplied", () => {
    render(<RunDivider createdAt="2026-07-14T08:05:00Z" />);
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("renders a Branch button that calls onBranch when clicked", () => {
    const onBranch = vi.fn();
    render(<RunDivider createdAt="2026-07-14T08:05:00Z" onBranch={onBranch} />);
    const button = screen.getByRole("button", { name: "Branch" });
    button.click();
    expect(onBranch).toHaveBeenCalledTimes(1);
  });

  it("shows a disabled 'Branching…' state while branching is true", () => {
    const onBranch = vi.fn();
    render(<RunDivider createdAt="2026-07-14T08:05:00Z" onBranch={onBranch} branching />);
    const button = screen.getByRole("button", { name: "Branching…" });
    expect(button).toBeDisabled();
    button.click();
    expect(onBranch).not.toHaveBeenCalled();
  });
});
