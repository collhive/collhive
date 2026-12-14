/**
 * Tests for FilterRow — the search box (labelled, forwards typing),
 * arbitrary filter children, and the right-pinned count.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { FilterRow } from "./FilterRow";

describe("FilterRow", () => {
  it("renders nothing extra when no search/count/children are given", () => {
    const { container } = render(<FilterRow />);
    expect(container.querySelectorAll("input").length).toBe(0);
  });

  it("renders a labelled search input and forwards typing", () => {
    const onChange = vi.fn();
    render(
      <FilterRow
        search={{ value: "", onChange, "aria-label": "Search users", placeholder: "Search" }}
      />
    );
    const input = screen.getByRole("textbox", { name: "Search users" });
    expect(input).toHaveAttribute("placeholder", "Search");
    fireEvent.change(input, { target: { value: "dana" } });
    expect(onChange).toHaveBeenCalledWith("dana");
  });

  it("renders children filter controls", () => {
    render(
      <FilterRow>
        <span>extra filter</span>
      </FilterRow>
    );
    expect(screen.getByText("extra filter")).toBeInTheDocument();
  });

  it("renders the count on the right", () => {
    render(<FilterRow count="212 users" />);
    expect(screen.getByText("212 users")).toBeInTheDocument();
  });
});
