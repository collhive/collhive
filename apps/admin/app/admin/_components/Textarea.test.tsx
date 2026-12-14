/**
 * Tests for Textarea — labelled multiline control, native prop
 * pass-through, and the design's `resize:none`/`height:auto` shape.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Textarea } from "./Textarea";

describe("Textarea", () => {
  it("renders a labelled textarea with the design's multiline shape", () => {
    render(<Textarea label="Message" id="msg" defaultValue="Hello" />);
    const textarea = screen.getByLabelText("Message") as HTMLTextAreaElement;
    expect(textarea).toHaveValue("Hello");
    expect(textarea.style.height).toBe("auto");
    expect(textarea.style.resize).toBe("none");
  });

  it("shows the error message and switches to the error border", () => {
    render(<Textarea label="Message" id="msg" error="Message is required." />);
    expect(screen.getByText("Message is required.")).toBeInTheDocument();
    expect(screen.getByLabelText("Message").style.border).toContain("var(--color-error)");
  });

  it("wires aria-invalid and aria-describedby to the real rendered error text", () => {
    render(<Textarea label="Message" id="msg" error="Message is required." />);
    const textarea = screen.getByLabelText("Message");
    expect(textarea).toHaveAttribute("aria-invalid", "true");
    const describedBy = textarea.getAttribute("aria-describedby");
    expect(describedBy).toBeTruthy();
    const errorEl = document.getElementById(describedBy as string);
    expect(errorEl).toHaveTextContent("Message is required.");
  });

  it("sets neither aria-invalid nor aria-describedby when there is no error", () => {
    render(<Textarea label="Message" id="msg" />);
    const textarea = screen.getByLabelText("Message");
    expect(textarea).not.toHaveAttribute("aria-invalid");
    expect(textarea).not.toHaveAttribute("aria-describedby");
  });
});
