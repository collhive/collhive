/**
 * Shared inline-style builder for the design's `.field input`/`.field
 * select`/`.field textarea` rule
 * — one function, not a copy per leaf component, so
 * `Input`/`Select`/`Textarea` can never drift on the base/focus/error
 * triad the way three independent literals would. Not a component
 * itself (lowercase, returns a style object) — outside `lint:components`'
 * scope by construction.
 *
 * Base: height 36px, sharp corners, a 4% wash background, 13px text.
 * Focus: border → `--color-accent-text` (the design's own
 * fidelity fix — the accent FILL, `--color-warm-authority`, is 2.01:1 as
 * a border on the light ground; accent-text clears >=4.6:1 there; both
 * are the same literal in dark, so this is dark-preserving) plus a
 * 2px accent-tinted ring. Error overrides focus when both would apply
 * (a field can't be simultaneously "just focused, no error" and "in
 * error" — `error` wins here too).
 */
import type { CSSProperties } from "react";

export function fieldControlStyle(opts: {
  focused?: boolean;
  error?: boolean;
  multiline?: boolean;
}): CSSProperties {
  const { focused, error, multiline } = opts;
  return {
    height: multiline ? "auto" : 36,
    padding: multiline ? "12px 12px" : "0 12px",
    lineHeight: multiline ? 1.5 : undefined,
    resize: multiline ? "none" : undefined,
    borderRadius: 0,
    background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
    border: error
      ? "1px solid var(--color-error)"
      : focused
        ? "1px solid var(--color-accent-text)"
        : "1px solid var(--color-border-dark)",
    boxShadow: error
      ? "0 0 0 2px color-mix(in srgb, var(--color-error) 15%, transparent)"
      : focused
        ? "0 0 0 2px color-mix(in srgb, var(--color-warm-authority) 15%, transparent)"
        : "none",
    color: "var(--color-text-primary)",
    fontSize: 13,
    width: "100%",
    fontFamily: "inherit",
  };
}
