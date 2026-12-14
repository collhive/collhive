/**
 * Tests for Select — labelled native select, option children, and the
 * additive error state.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Select } from "./Select";

describe("Select", () => {
  it("renders a labelled select with its option children", () => {
    render(
      <Select label="Role" id="role" defaultValue="marketing">
        <option value="marketing">Marketing</option>
        <option value="sales">Sales Team</option>
      </Select>
    );
    const select = screen.getByLabelText("Role") as HTMLSelectElement;
    expect(select).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Sales Team" })).toBeInTheDocument();
  });

  it("shows the error message and switches to the error border", () => {
    render(
      <Select label="Role" id="role" error="Pick a role.">
        <option value="">—</option>
      </Select>
    );
    expect(screen.getByText("Pick a role.")).toBeInTheDocument();
    expect(screen.getByLabelText("Role").style.border).toContain("var(--color-error)");
  });

  it("wires aria-invalid and aria-describedby to the real rendered error text", () => {
    render(
      <Select label="Role" id="role" error="Pick a role.">
        <option value="">—</option>
      </Select>
    );
    const select = screen.getByLabelText("Role");
    expect(select).toHaveAttribute("aria-invalid", "true");
    const describedBy = select.getAttribute("aria-describedby");
    expect(describedBy).toBeTruthy();
    const errorEl = document.getElementById(describedBy as string);
    expect(errorEl).toHaveTextContent("Pick a role.");
  });

  it("sets neither aria-invalid nor aria-describedby when there is no error", () => {
    render(
      <Select label="Role" id="role">
        <option value="">—</option>
      </Select>
    );
    const select = screen.getByLabelText("Role");
    expect(select).not.toHaveAttribute("aria-invalid");
    expect(select).not.toHaveAttribute("aria-describedby");
  });
});
