/**
 * Inline-style counterparts of the admin portal's shared controls:
 * `.btn.primary|secondary|ghost|danger` (+ `.sm`) and `.pill`. Plain objects, no React: the full-screen
 * pages (Connected Integrations, Automations, Teach a skill, ...) spread them
 * into `style` so each button and badge is drawn one way, in either theme.
 * Tokens only; square corners; the danger button is the outlined one (the original
 * design replaced the solid-red fill, which put white on --color-error at 3.3:1).
 */
import type { CSSProperties } from "react";

export type ChatButtonVariant = "primary" | "secondary" | "ghost" | "danger";

const BUTTON_VARIANT: Record<ChatButtonVariant, CSSProperties> = {
  primary: {
    background: "var(--color-warm-authority)",
    color: "var(--color-on-accent)",
    borderColor: "transparent",
  },
  secondary: {
    background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
    color: "var(--color-text-primary)",
    borderColor: "var(--color-border-dark)",
  },
  ghost: {
    background: "transparent",
    color: "var(--color-text-secondary)",
    borderColor: "var(--color-border-dark)",
  },
  danger: {
    background: "transparent",
    color: "var(--color-error-on-elevated)",
    borderColor: "color-mix(in srgb, var(--color-error) 40%, transparent)",
  },
};

export function chatButtonStyle(
  variant: ChatButtonVariant,
  opts: { small?: boolean; disabled?: boolean } = {}
): CSSProperties {
  const small = opts.small ?? false;
  return {
    display: "inline-flex",
    alignItems: "center",
    justifyContent: "center",
    gap: 8,
    height: small ? 30 : 36,
    padding: small ? "0 12px" : "0 16px",
    fontSize: small ? 11 : 12,
    fontWeight: 600,
    letterSpacing: "0.02em",
    fontFamily: "inherit",
    border: "1px solid transparent",
    borderRadius: 0,
    whiteSpace: "nowrap",
    cursor: opts.disabled ? "default" : "pointer",
    opacity: opts.disabled ? 0.6 : 1,
    ...BUTTON_VARIANT[variant],
  };
}

export type ChatPillVariant = "success" | "muted" | "error" | "warn" | "accent";

const PILL_VARIANT: Record<ChatPillVariant, CSSProperties> = {
  success: {
    color: "var(--color-success)",
    borderColor: "color-mix(in srgb, var(--color-success) 40%, transparent)",
  },
  muted: { color: "var(--color-text-secondary)", borderColor: "var(--color-border-dark)" },
  error: {
    color: "var(--color-error-on-elevated)",
    borderColor: "color-mix(in srgb, var(--color-error) 40%, transparent)",
  },
  warn: {
    color: "var(--color-attention)",
    borderColor: "color-mix(in srgb, var(--color-attention) 40%, transparent)",
  },
  accent: { color: "var(--color-accent-text)", borderColor: "var(--color-border-accent)" },
};

/** The `.pill`: 10px/600, uppercase labels, 1px tinted border. The
 * wash behind it is left out (the admin portal drops it in light; the probe
 * measured the dark wash at 3.9:1 for success text, so both themes go without). */
export function chatPillStyle(variant: ChatPillVariant): CSSProperties {
  return {
    display: "inline-flex",
    alignItems: "center",
    gap: 4,
    fontSize: 10,
    fontWeight: 600,
    letterSpacing: "0.03em",
    padding: "4px 8px",
    border: "1px solid transparent",
    borderRadius: 0,
    background: "transparent",
    flexShrink: 0,
    ...PILL_VARIANT[variant],
  };
}
