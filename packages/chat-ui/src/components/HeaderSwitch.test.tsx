import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import HeaderSwitch from "./HeaderSwitch";

describe("HeaderSwitch", () => {
  it("is a switch that reports its state and toggles on click", () => {
    const onToggle = vi.fn();
    const { rerender } = render(<HeaderSwitch label="DETAILED" on={false} onToggle={onToggle} />);
    const sw = screen.getByRole("switch");
    expect(sw.getAttribute("aria-checked")).toBe("false");
    fireEvent.click(sw);
    expect(onToggle).toHaveBeenCalledTimes(1);
    rerender(<HeaderSwitch label="DETAILED" on onToggle={onToggle} />);
    expect(screen.getByRole("switch").getAttribute("aria-checked")).toBe("true");
  });

  it("is square, on the on-accent knob over the accent fill", () => {
    render(<HeaderSwitch label="DETAILED" on onToggle={() => {}} />);
    const sw = screen.getByRole("switch");
    expect(sw.style.borderRadius).toBe("");
    expect(sw.style.background).toContain("--color-warm-authority");
    expect((sw.firstElementChild as HTMLElement).style.background).toContain("--color-on-accent");
  });

  it("paints the debug tone with --color-info, never the retired --color-debug", () => {
    render(<HeaderSwitch label="DEBUG" on onToggle={() => {}} tone="debug" />);
    const sw = screen.getByRole("switch");
    expect(sw.style.background).toContain("--color-info");
    expect(document.body.innerHTML).not.toContain("--color-debug");
  });
});
