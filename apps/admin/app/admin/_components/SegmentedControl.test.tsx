/**
 * Tests for SegmentedControl — radiogroup semantics, click selection,
 * and arrow-key navigation moving both focus and selection.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { SegmentedControl } from "./SegmentedControl";

const OPTIONS = [
  { value: "all", label: "All" },
  { value: "local", label: "Local" },
  { value: "sso", label: "SSO" },
] as const;

describe("SegmentedControl", () => {
  it("renders a radiogroup with one checked radio matching value", () => {
    render(
      <SegmentedControl aria-label="Source" options={OPTIONS} value="local" onChange={vi.fn()} />
    );
    expect(screen.getByRole("radiogroup", { name: "Source" })).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Local" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("radio", { name: "All" })).toHaveAttribute("aria-checked", "false");
  });

  it("calls onChange with the clicked segment's value", () => {
    const onChange = vi.fn();
    render(
      <SegmentedControl aria-label="Source" options={OPTIONS} value="all" onChange={onChange} />
    );
    screen.getByRole("radio", { name: "SSO" }).click();
    expect(onChange).toHaveBeenCalledWith("sso");
  });

  it("only the checked segment is in the tab order (roving tabindex)", () => {
    render(
      <SegmentedControl aria-label="Source" options={OPTIONS} value="local" onChange={vi.fn()} />
    );
    expect(screen.getByRole("radio", { name: "Local" })).toHaveAttribute("tabindex", "0");
    expect(screen.getByRole("radio", { name: "All" })).toHaveAttribute("tabindex", "-1");
    expect(screen.getByRole("radio", { name: "SSO" })).toHaveAttribute("tabindex", "-1");
  });

  it("ArrowRight moves selection to the next segment, wrapping at the end", () => {
    const onChange = vi.fn();
    render(
      <SegmentedControl aria-label="Source" options={OPTIONS} value="sso" onChange={onChange} />
    );
    const sso = screen.getByRole("radio", { name: "SSO" });
    sso.focus();
    fireEvent.keyDown(sso, { key: "ArrowRight" });
    expect(onChange).toHaveBeenCalledWith("all");
  });

  it("ArrowLeft moves selection to the previous segment", () => {
    const onChange = vi.fn();
    render(
      <SegmentedControl aria-label="Source" options={OPTIONS} value="local" onChange={onChange} />
    );
    const local = screen.getByRole("radio", { name: "Local" });
    local.focus();
    fireEvent.keyDown(local, { key: "ArrowLeft" });
    expect(onChange).toHaveBeenCalledWith("all");
  });
});
