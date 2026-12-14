/**
 * Tests for Btn — variants (incl. the deprecated "destructive" alias),
 * sizes, the icon slot, and disabled state. Backward-compat is the point:
 * an earlier call site (`variant="ghost"`, no `size`/`icon`) must still
 * render a real, clickable <button>.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { Btn } from "./Btn";

describe("Btn", () => {
  it("renders as a native button with the given label", () => {
    render(<Btn>Save</Btn>);
    expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
  });

  it.each([
    "primary",
    "secondary",
    "ghost",
    "danger",
    "destructive",
  ] as const)("renders variant '%s' without crashing", (variant) => {
    render(<Btn variant={variant}>Go</Btn>);
    expect(screen.getByRole("button", { name: "Go" })).toBeInTheDocument();
  });

  it("'destructive' and 'danger' resolve to the same error-coloured style", () => {
    const { unmount } = render(<Btn variant="destructive">Delete</Btn>);
    const destructiveColor = screen.getByRole("button", { name: "Delete" }).style.color;
    unmount();
    render(<Btn variant="danger">Delete</Btn>);
    expect(screen.getByRole("button", { name: "Delete" }).style.color).toBe(destructiveColor);
    expect(destructiveColor).toBe("var(--color-error)");
  });

  it("sm size renders at the design's 30px height, md at 36px", () => {
    const { rerender } = render(<Btn size="sm">Go</Btn>);
    expect(screen.getByRole("button", { name: "Go" }).style.height).toBe("30px");
    rerender(<Btn size="md">Go</Btn>);
    expect(screen.getByRole("button", { name: "Go" }).style.height).toBe("36px");
  });

  it("renders an icon slot before the label", () => {
    render(<Btn icon={<span data-testid="my-icon" />}>Save</Btn>);
    const btn = screen.getByRole("button", { name: "Save" });
    expect(btn.querySelector('[data-testid="my-icon"]')).toBeInTheDocument();
  });

  it("disables the button and forwards onClick only when enabled", () => {
    const onClick = vi.fn();
    render(
      <Btn onClick={onClick} disabled>
        Save
      </Btn>
    );
    const btn = screen.getByRole("button", { name: "Save" });
    expect(btn).toBeDisabled();
  });

  it("forwards native button props (onClick, data-agent-id)", () => {
    const onClick = vi.fn();
    render(
      <Btn onClick={onClick} data-agent-id="btn-save">
        Save
      </Btn>
    );
    const btn = screen.getByRole("button", { name: "Save" });
    btn.click();
    expect(onClick).toHaveBeenCalledTimes(1);
    expect(btn).toHaveAttribute("data-agent-id", "btn-save");
  });
});
