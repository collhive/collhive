/**
 * Sociable tests for SkillMutatingBadge.
 *
 * The cluster under test: SkillMutatingBadge (pure presentational — no external seams).
 * No mocks needed: renders entirely from props.
 *
 * Behaviour verified:
 *   1. mutating=null renders the "unclassified" label with the fail-safe tooltip.
 *   2. mutating=false renders the "read-only" label.
 *   3. mutating=true renders the "writes" label.
 *   4. mutating=undefined is treated the same as null (unclassified).
 */

import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { SkillMutatingBadge } from "./SkillMutatingBadge";

describe("SkillMutatingBadge — classification labels", () => {
  it("renders 'unclassified' when mutating is null", () => {
    render(<SkillMutatingBadge mutating={null} />);
    const badge = screen.getByText("unclassified");
    expect(badge).toBeInTheDocument();
    expect(badge).toHaveAttribute("title", expect.stringContaining("Never retried"));
  });

  it("renders 'read-only' when mutating is false", () => {
    render(<SkillMutatingBadge mutating={false} />);
    expect(screen.getByText("read-only")).toBeInTheDocument();
  });

  it("renders 'writes' when mutating is true", () => {
    render(<SkillMutatingBadge mutating={true} />);
    expect(screen.getByText("writes")).toBeInTheDocument();
  });

  it("treats undefined the same as null (unclassified)", () => {
    render(<SkillMutatingBadge mutating={undefined} />);
    expect(screen.getByText("unclassified")).toBeInTheDocument();
  });
});
