/**
 * Pill — the one status-badge component from the restyle
 * (the design's `.pill`/`.pill.success`/
 * `.pill.error`/`.pill.muted`/`.pill.accent-outline`/`.pill.warn`).
 * Five variants:
 *
 *  - `success` / `error` / `warn` use the `--pill-wash-*` tokens added in
 *    globals.css rather than a literal `color-mix()` — those tokens
 *    already encode the light-theme fix described in globals.css (a same-hue wash under a same-hue text/dot loses contrast
 *    fast once something darker sits behind it; dropped to `transparent`
 *    in light, text/dot alone carry the colour there) — see globals.css's
 *    `--pill-wash-success`/`-error`/`-attention` block and StatusBadge.tsx's
 *    own header comment for the fuller account of the same bug class.
 *    `warn` maps to `--pill-wash-attention` (the design's `.pill.warn` is
 *    coloured `--color-attention`, same token StatusBadge/the dev-bypass
 *    pill already use under that name).
 *  - `muted` / `accent-outline` need no wash token: both are already
 *    either a flat low-alpha neutral wash (`muted`) or fully transparent
 *    with just a border+text colour (`accent-outline`) in the design
 *    itself, in both themes.
 *
 * Renders a `<span>` (inline status text, not an interactive control —
 * no button role, no dot: the design's pill carries no separate dot
 * element, unlike the older StatusBadge component this does not replace).
 */
const VARIANT_STYLE: Record<PillVariant, { color: string; background: string; border: string }> = {
  success: {
    color: "var(--color-success)",
    background: "var(--pill-wash-success)",
    border: "color-mix(in srgb, var(--color-success) 40%, transparent)",
  },
  // --color-error-on-elevated, not --color-error: same
  // double-nested-wash contrast bug as StatusBadge's own error/rbac_denied/
  // failed variants — see that file's header comment for the measured
  // numbers. The border keeps --color-error (a translucent border, not
  // text, is outside the text-contrast floor this fix is about).
  error: {
    color: "var(--color-error-on-elevated)",
    background: "var(--pill-wash-error)",
    border: "color-mix(in srgb, var(--color-error) 40%, transparent)",
  },
  warn: {
    color: "var(--color-attention)",
    background: "var(--pill-wash-attention)",
    border: "color-mix(in srgb, var(--color-attention) 40%, transparent)",
  },
  muted: {
    color: "var(--color-text-muted)",
    background: "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
    border: "var(--color-border-dark)",
  },
  "accent-outline": {
    color: "var(--color-accent-text)",
    background: "transparent",
    border: "var(--color-border-accent)",
  },
};

export type PillVariant = "success" | "error" | "warn" | "muted" | "accent-outline";

export function Pill({
  variant = "muted",
  children,
}: {
  variant?: PillVariant;
  children: React.ReactNode;
}) {
  const s = VARIANT_STYLE[variant];
  return (
    <span
      className="inline-flex items-center gap-1 rounded-none px-2 py-1 text-[10px] font-semibold"
      style={{
        letterSpacing: "0.03em",
        color: s.color,
        background: s.background,
        border: `1px solid ${s.border}`,
      }}
    >
      {children}
    </span>
  );
}
