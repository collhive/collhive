/**
 * Tests for InlinePanel — title, children, Close, and focus management.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { InlinePanel } from "./InlinePanel";

describe("InlinePanel", () => {
  it("renders the title and children", () => {
    render(
      <InlinePanel title="Test operation · google-calendar.create_event" onClose={vi.fn()}>
        <pre>{'{ "summary": "Kickoff call" }'}</pre>
      </InlinePanel>
    );
    expect(screen.getByText("Test operation · google-calendar.create_event")).toBeInTheDocument();
    expect(screen.getByText('{ "summary": "Kickoff call" }')).toBeInTheDocument();
  });

  it("calls onClose when Close is clicked", () => {
    const onClose = vi.fn();
    render(
      <InlinePanel title="Test" onClose={onClose}>
        body
      </InlinePanel>
    );
    screen.getByRole("button", { name: "Close" }).click();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  describe("focus management", () => {
    it("focuses the first control in the CONTENT, not the header's own Close button, on mount", () => {
      render(
        <InlinePanel title="Edit Role" onClose={vi.fn()}>
          <input aria-label="Name" defaultValue="Sales Team" />
        </InlinePanel>
      );
      expect(screen.getByLabelText("Name")).toHaveFocus();
      expect(screen.getByRole("button", { name: "Close" })).not.toHaveFocus();
    });

    it("Escape calls onClose", () => {
      const onClose = vi.fn();
      render(
        <InlinePanel title="Edit Role" onClose={onClose}>
          <input aria-label="Name" defaultValue="Sales Team" />
        </InlinePanel>
      );
      fireEvent.keyDown(screen.getByLabelText("Name"), { key: "Escape" });
      expect(onClose).toHaveBeenCalledTimes(1);
    });

    it("Tab wraps across the whole panel, header Close included", () => {
      render(
        <InlinePanel title="Edit Role" onClose={vi.fn()}>
          <input aria-label="Name" defaultValue="Sales Team" />
        </InlinePanel>
      );
      const name = screen.getByLabelText("Name");
      fireEvent.keyDown(name, { key: "Tab" });
      expect(screen.getByRole("button", { name: "Close" })).toHaveFocus();
    });
  });
});
