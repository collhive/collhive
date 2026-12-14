/**
 * Tests for Pill — renders children for every variant, defaults to
 * muted, and (proven
 * vacuous otherwise: mutating `error`'s background to
 * `--pill-wash-success` left this file 7/7 green because only
 * `success` was ever asserted) every variant's own colour/background
 * token, not just one.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Pill } from "./Pill";

describe("Pill", () => {
  it.each([
    "success",
    "error",
    "warn",
    "muted",
    "accent-outline",
  ] as const)("renders its children for variant '%s'", (variant) => {
    render(<Pill variant={variant}>Active</Pill>);
    expect(screen.getByText("Active")).toBeInTheDocument();
  });

  it("defaults to the muted variant when none is given", () => {
    render(<Pill>SSO</Pill>);
    const el = screen.getByText("SSO");
    expect(el.style.color).toBe("var(--color-text-muted)");
  });

  it.each([
    ["success", "var(--color-success)", "var(--pill-wash-success)"],
    ["error", "var(--color-error-on-elevated)", "var(--pill-wash-error)"],
    ["warn", "var(--color-attention)", "var(--pill-wash-attention)"],
    [
      "muted",
      "var(--color-text-muted)",
      "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
    ],
    ["accent-outline", "var(--color-accent-text)", "transparent"],
  ] as const)("variant '%s' reads its own colour ('%s') and background ('%s') token, not a mismatched one", (variant, expectedColor, expectedBackground) => {
    render(<Pill variant={variant}>Active</Pill>);
    const el = screen.getByText("Active");
    expect(el.style.color).toBe(expectedColor);
    expect(el.style.background).toBe(expectedBackground);
  });
});
