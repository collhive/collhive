/**
 * Tests for InlineRevealBand — renders the one-time secret in a real
 * readOnly input, copies it to the clipboard (the external seam, mocked
 * here) ONLY claiming success when the write actually resolves, falls
 * back to a select-on-focus input otherwise, and manages focus like
 * every other inline surface.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { InlineRevealBand } from "./InlineRevealBand";

describe("InlineRevealBand", () => {
  beforeEach(() => {
    Object.assign(navigator, { clipboard: { writeText: vi.fn().mockResolvedValue(undefined) } });
  });

  it("renders the label, meta and the secret value in a readOnly input", () => {
    render(
      <InlineRevealBand
        label="Setup link"
        meta="priya.nair@acme.com"
        value="https://collhive.acme.com/setup/abc123"
        onDone={vi.fn()}
      />
    );
    expect(screen.getByText("Setup link")).toBeInTheDocument();
    expect(screen.getByText("priya.nair@acme.com")).toBeInTheDocument();
    const input = screen.getByDisplayValue("https://collhive.acme.com/setup/abc123");
    expect(input).toHaveAttribute("readonly");
    expect(screen.getByText("Shown once")).toBeInTheDocument();
  });

  it("copies the value to the clipboard and shows Copied only once the write resolves", async () => {
    render(<InlineRevealBand label="Setup link" value="secret-value" onDone={vi.fn()} />);
    screen.getByRole("button", { name: /Copy/ }).click();
    await waitFor(() => expect(navigator.clipboard.writeText).toHaveBeenCalledWith("secret-value"));
    await waitFor(() => expect(screen.getByRole("button", { name: "Copied" })).toBeInTheDocument());
  });

  it("shows 'Select and copy' (not 'Copied') and selects the value when the clipboard write rejects", async () => {
    Object.assign(navigator, {
      clipboard: { writeText: vi.fn().mockRejectedValue(new Error("denied")) },
    });
    render(<InlineRevealBand label="Setup link" value="secret-value" onDone={vi.fn()} />);
    screen.getByRole("button", { name: /Copy/ }).click();

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Select and copy" })).toBeInTheDocument()
    );
    expect(screen.queryByRole("button", { name: "Copied" })).not.toBeInTheDocument();
    expect(screen.getByDisplayValue("secret-value")).toHaveFocus();
  });

  it("shows 'Select and copy' when navigator.clipboard itself is unavailable (no writeText call at all, no `?.` swallowing it)", async () => {
    Object.assign(navigator, { clipboard: undefined });
    render(<InlineRevealBand label="Setup link" value="secret-value" onDone={vi.fn()} />);
    screen.getByRole("button", { name: /Copy/ }).click();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Select and copy" })).toBeInTheDocument()
    );
  });

  it("the value is a real readOnly input (a native tab stop with built-in keyboard selection), not a bare span", () => {
    render(<InlineRevealBand label="Setup link" value="secret-value" onDone={vi.fn()} />);
    const input = screen.getByDisplayValue("secret-value");
    expect(input.tagName).toBe("INPUT");
    expect(input).toHaveAttribute("readonly");
  });

  it("the value box never collapses below 240px (but never overflows the band either), even with a long meta", () => {
    // 59 characters — the exact length measured against this fix.
    const longEmail = "priya.nair.from.the.field-sales-teams-in-emea@acme-corp.com";
    expect(longEmail.length).toBe(59);
    render(
      <InlineRevealBand label="Setup link" value="secret-value" meta={longEmail} onDone={vi.fn()} />
    );
    const input = screen.getByDisplayValue("secret-value");
    expect(input.style.minWidth).toBe("min(240px, 100%)");
    // meta truncates with its own title instead of pushing the value
    // box narrower.
    const metaEl = screen.getByTitle(longEmail);
    expect(metaEl).toHaveTextContent(longEmail);
    // Truncation is via Tailwind classes, not inline style (jsdom has no
    // real stylesheet to resolve them against, so assert the classes
    // themselves, not their computed effect).
    expect(metaEl.className).toContain("whitespace-nowrap");
    expect(metaEl.className).toContain("text-ellipsis");
  });

  it("selects the value on focus", () => {
    render(<InlineRevealBand label="Setup link" value="secret-value" onDone={vi.fn()} />);
    const input = screen.getByDisplayValue("secret-value") as HTMLInputElement;
    input.focus();
    expect(input.selectionStart).toBe(0);
    expect(input.selectionEnd).toBe("secret-value".length);
  });

  it("calls onDone when Done is clicked", () => {
    const onDone = vi.fn();
    render(<InlineRevealBand label="Setup link" value="secret-value" onDone={onDone} />);
    screen.getByRole("button", { name: "Done" }).click();
    expect(onDone).toHaveBeenCalledTimes(1);
  });

  describe("focus management", () => {
    it("focuses the value input on mount", () => {
      render(<InlineRevealBand label="Setup link" value="secret-value" onDone={vi.fn()} />);
      expect(screen.getByDisplayValue("secret-value")).toHaveFocus();
    });

    it("Escape does NOT call onDone or dismiss the band — the one-time link stays (the deleted SetupLinkModal set dismissOnEscape={false} for the identical reason)", () => {
      const onDone = vi.fn();
      render(<InlineRevealBand label="Setup link" value="secret-value" onDone={onDone} />);
      const input = screen.getByDisplayValue("secret-value");
      fireEvent.keyDown(input, { key: "Escape" });
      expect(onDone).not.toHaveBeenCalled();
      // The band — and the link — are still there.
      expect(screen.getByDisplayValue("secret-value")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Done" })).toBeInTheDocument();
    });
  });
});
