/**
 * Tests for LocalFileButton — the Electron-only native file-picker trigger.
 *
 * Sociable: renders the real component; no mocking of internal collaborators.
 * The only "seam" is the onPickFile prop, which is the component's defined API.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import LocalFileButton from "./LocalFileButton";

describe("LocalFileButton", () => {
  it("renders a button with aria-label 'Insert local file path'", () => {
    render(<LocalFileButton onPickFile={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Insert local file path" })).toBeInTheDocument();
  });

  it("renders with a title that references local files for tools", () => {
    render(<LocalFileButton onPickFile={vi.fn()} />);
    const btn = screen.getByRole("button", { name: "Insert local file path" });
    expect(btn).toHaveAttribute("title", "Reference a local file (for tools)");
  });

  it("calls onPickFile when clicked", async () => {
    const onPickFile = vi.fn();
    render(<LocalFileButton onPickFile={onPickFile} />);
    await userEvent.click(screen.getByRole("button", { name: "Insert local file path" }));
    expect(onPickFile).toHaveBeenCalledTimes(1);
  });

  it("is disabled when disabled=true", () => {
    render(<LocalFileButton onPickFile={vi.fn()} disabled />);
    expect(screen.getByRole("button", { name: "Insert local file path" })).toBeDisabled();
  });

  it("does not call onPickFile when disabled and clicked", async () => {
    const onPickFile = vi.fn();
    render(<LocalFileButton onPickFile={onPickFile} disabled />);
    await userEvent.click(screen.getByRole("button", { name: "Insert local file path" }), {
      // userEvent respects disabled attribute and skips the click; just verify fn not called
    });
    expect(onPickFile).not.toHaveBeenCalled();
  });
});
