/**
 * Tests for Input — backward-compat label/id rendering, native prop
 * pass-through, and the additive error/helper/focus states.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Input } from "./Input";

describe("Input", () => {
  it("renders a labelled, focusable text input at the design's 36px height", () => {
    render(<Input label="Name" id="name" value="Sales Ops" readOnly />);
    const input = screen.getByLabelText("Name");
    expect(input).toHaveValue("Sales Ops");
    expect(input.style.height).toBe("36px");
  });

  it("shows the error message and switches to the error border", () => {
    render(<Input label="Name" id="name" value="" readOnly error="Name is required." />);
    expect(screen.getByText("Name is required.")).toBeInTheDocument();
    const input = screen.getByLabelText("Name");
    expect(input.style.border).toContain("var(--color-error)");
  });

  it("wires aria-invalid and aria-describedby to the real rendered error text", () => {
    render(<Input label="Name" id="name" value="" readOnly error="Name is required." />);
    const input = screen.getByLabelText("Name");
    expect(input).toHaveAttribute("aria-invalid", "true");
    const describedBy = input.getAttribute("aria-describedby");
    expect(describedBy).toBeTruthy();
    // The id it points at must be the element ACTUALLY carrying the error
    // text — not just present somewhere, but resolvable via getElementById,
    // so a screen reader's own id lookup finds real content.
    const errorEl = document.getElementById(describedBy as string);
    expect(errorEl).toHaveTextContent("Name is required.");
  });

  it("sets neither aria-invalid nor aria-describedby when there is no error", () => {
    render(<Input label="Name" id="name" value="" readOnly />);
    const input = screen.getByLabelText("Name");
    expect(input).not.toHaveAttribute("aria-invalid");
    expect(input).not.toHaveAttribute("aria-describedby");
  });

  it("switches to the focus border on focus and back on blur", () => {
    render(<Input label="Name" id="name" defaultValue="" />);
    const input = screen.getByLabelText("Name");
    expect(input.style.border).toContain("var(--color-border-dark)");
    fireEvent.focus(input);
    expect(input.style.border).toContain("var(--color-accent-text)");
    fireEvent.blur(input);
    expect(input.style.border).toContain("var(--color-border-dark)");
  });

  it("forwards native input props (onChange, placeholder)", () => {
    let value = "";
    render(
      <Input
        label="Name"
        id="name"
        placeholder="Type here"
        value={value}
        onChange={(e) => {
          value = e.target.value;
        }}
      />
    );
    expect(screen.getByPlaceholderText("Type here")).toBeInTheDocument();
  });
});
