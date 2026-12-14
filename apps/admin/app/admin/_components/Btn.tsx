"use client";

import { useState } from "react";

/**
 * Btn — four variants (primary/secondary/ghost/danger),
 * two sizes (md default/sm), an optional leading icon slot — all additive.
 *
 * **No `text-transform: uppercase`**: the design's `.btn` sets no
 * text-transform, and every button in the design
 * renders mixed case ("Primary", "Delete", "Cancel", "Copy", "Done").
 * The uppercase treatment this file carried was never in the design —
 * removed. This changes the rendered label of every existing `<Btn>`
 * call site (~69), which is expected: the button ITSELF restyles, no
 * page markup changes.
 *
 * **Backward compatible on purpose**: every earlier call site passes only
 * `variant` (`"primary"` | `"ghost"` | `"destructive"`) and children/native
 * button props, with no `size`/`icon` — none of those call sites needed a
 * change for this restyle. `"destructive"` is kept as a deprecated alias
 * for the design's own `"danger"` name (`disabled`) so no caller had to be
 * touched; new call sites should prefer `"danger"`.
 *
 * Hover state (the design's own separate hover swatches — `filter:
 * brightness(1.08)` plus, for secondary/ghost, a border/text-colour
 * change) is tracked with plain `useState` rather than a CSS pseudo-class,
 * since every colour here is an inline-style token reference, not a
 * class — consistent with this file's pre-existing inline-style approach
 * (`AdminShell.tsx`'s nav items do the same for `active`).
 */
export type BtnVariant = "primary" | "secondary" | "ghost" | "danger" | "destructive";
export type BtnSize = "md" | "sm";

interface VariantStyle {
  background: string;
  hoverBackground?: string;
  color: string;
  hoverColor?: string;
  border: string;
  hoverBorder?: string;
}

function variantStyle(variant: BtnVariant): VariantStyle {
  switch (variant) {
    case "primary":
      return {
        background: "var(--color-warm-authority)",
        // --color-on-accent, never --color-ink: `ink` flips with the theme
        // (near-black in dark, near-white in light — right for the page
        // GROUND, wrong for text sitting ON a solid accent fill). on-accent
        // is the one token that's fixed dark ink in both themes for exactly
        // this job — see its own comment in tokens.css. Using `ink` here
        // was a real light-theme bug: 2.01:1 on the gold fill, caught by
        // apps/admin/e2e/contrast.spec.ts.
        color: "var(--color-on-accent)",
        border: "1px solid transparent",
      };
    case "secondary":
      return {
        background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
        color: "var(--color-text-primary)",
        border: "1px solid var(--color-border-dark)",
        hoverBorder: "1px solid var(--color-border-accent)",
      };
    case "ghost":
      return {
        background: "transparent",
        color: "var(--color-text-secondary)",
        hoverColor: "var(--color-text-primary)",
        border: "1px solid var(--color-border-dark)",
        hoverBorder: "1px solid var(--color-border-accent)",
      };
    case "danger":
    case "destructive":
      return {
        background: "transparent",
        hoverBackground: "color-mix(in srgb, var(--color-error) 10%, transparent)",
        color: "var(--color-error)",
        border: "1px solid color-mix(in srgb, var(--color-error) 40%, transparent)",
      };
  }
}

/** The inline style of a button of *variant* and *size* (shared with `BtnLink`). */
export function btnStyle(
  variant: BtnVariant,
  size: BtnSize,
  hovered: boolean,
  disabled?: boolean
): React.CSSProperties {
  const v = variantStyle(variant);
  return {
    height: size === "sm" ? 30 : 36,
    padding: size === "sm" ? "0 12px" : "0 16px",
    fontSize: size === "sm" ? 11 : 12,
    letterSpacing: "0.02em",
    background: (hovered && v.hoverBackground) || v.background,
    color: (hovered && v.hoverColor) || v.color,
    border: (hovered && v.hoverBorder) || v.border,
    filter: hovered && !disabled ? "brightness(1.08)" : undefined,
  };
}

export function Btn({
  variant = "primary",
  size = "md",
  icon,
  children,
  style,
  ...props
}: {
  variant?: BtnVariant;
  size?: BtnSize;
  /** Optional leading icon — rendered before `children`, sized to the design's 13-14px icon slot. */
  icon?: React.ReactNode;
} & React.ButtonHTMLAttributes<HTMLButtonElement>) {
  const [hovered, setHovered] = useState(false);
  const base = btnStyle(variant, size, hovered, props.disabled);

  return (
    <button
      type="button"
      className="inline-flex items-center gap-2 rounded-none text-xs font-semibold disabled:opacity-40"
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
      style={{ ...base, ...style }}
      {...props}
    >
      {icon}
      {children}
    </button>
  );
}
