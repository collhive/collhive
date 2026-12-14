/**
 * Tests for InlineEditorBand — renders its field children, gates Save on
 * `saveDisabled`, forwards Cancel/Save, cancels on Escape, and manages
 * focus like a modal would.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { InlineEditorBand } from "./InlineEditorBand";

describe("InlineEditorBand", () => {
  it("renders its children", () => {
    render(
      <InlineEditorBand onCancel={vi.fn()} onSave={vi.fn()}>
        <label htmlFor="role">Change role</label>
      </InlineEditorBand>
    );
    expect(screen.getByText("Change role")).toBeInTheDocument();
  });

  it("disables Save while saveDisabled, enables once not", () => {
    const { rerender } = render(
      <InlineEditorBand onCancel={vi.fn()} onSave={vi.fn()} saveDisabled>
        field
      </InlineEditorBand>
    );
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    rerender(
      <InlineEditorBand onCancel={vi.fn()} onSave={vi.fn()} saveDisabled={false}>
        field
      </InlineEditorBand>
    );
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("calls onSave/onCancel when clicked", () => {
    const onSave = vi.fn();
    const onCancel = vi.fn();
    render(
      <InlineEditorBand onCancel={onCancel} onSave={onSave}>
        field
      </InlineEditorBand>
    );
    screen.getByRole("button", { name: "Save" }).click();
    screen.getByRole("button", { name: "Cancel" }).click();
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("calls onCancel on Escape", () => {
    const onCancel = vi.fn();
    const { container } = render(
      <InlineEditorBand onCancel={onCancel} onSave={vi.fn()}>
        field
      </InlineEditorBand>
    );
    fireEvent.keyDown(container.firstChild as HTMLElement, { key: "Escape" });
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  describe("focus management", () => {
    it("focuses the first control (the field being edited) on mount", () => {
      render(
        <InlineEditorBand onCancel={vi.fn()} onSave={vi.fn()}>
          <select aria-label="Role">
            <option>employee</option>
          </select>
        </InlineEditorBand>
      );
      expect(screen.getByLabelText("Role")).toHaveFocus();
    });

    it("Tab from Save wraps back to the field", () => {
      render(
        <InlineEditorBand onCancel={vi.fn()} onSave={vi.fn()}>
          <select aria-label="Role">
            <option>employee</option>
          </select>
        </InlineEditorBand>
      );
      const save = screen.getByRole("button", { name: "Save" });
      save.focus();
      fireEvent.keyDown(save, { key: "Tab" });
      expect(screen.getByLabelText("Role")).toHaveFocus();
    });
  });
});
