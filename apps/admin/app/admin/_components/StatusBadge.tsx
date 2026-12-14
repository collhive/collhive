/**
 * `--pill-wash-success`/`--pill-wash-error` (globals.css), not a literal
 * `color-mix()`: the widened contrast
 * walk caught the "Confirmed" badge at 4.16:1 in light theme —
 * `--color-success` used as literal foreground text on a wash of
 * itself. Same root cause as UserAvatar/PersonaAvatar's fill-vs-text
 * bug, but the fix here follows the design's success and error pills
 * instead: drop the wash to transparent in
 * light (text/dot carry the colour on the bare surface, which clears
 * 4.95-5.09:1), keep dark's literal wash unscoped. See globals.css's
 * `--pill-wash-*` block for the full rationale and the verified numbers.
 *
 * `--color-error-on-elevated`, not `--color-error`, for error/rbac_denied/
 * failed: "Error"/"RBAC
 * Denied" on the Overview's Recent Activity list (which nests this
 * badge's own 15% wash INSIDE `Card.tsx`'s own 3% wash, over the page's
 * `--color-ink` ground — a second layer of compositing the token-pairs
 * unit test can't see, only the live Playwright contrast walk can)
 * measure 4.23-4.25:1 in dark, under the 4.5 floor — the same
 * "literal --color-error text on a wash of itself" bug class as the
 * light-theme fix above, just a dark-theme, double-nested-wash instance
 * of it. `--color-error-on-elevated` already exists for exactly this
 * job (ConfirmModal's danger button on `--color-surface-elevated`)
 * and clears every background this badge actually renders on: 5.10:1 on
 * the Overview's double-nested wash, 4.57:1 -> comfortably higher on the
 * Audit page's single-wash table rows (both measured directly, see
 * tokens.contrast.test.ts's own new pairs for the token-level floor).
 * Light is unaffected — `--color-error-on-elevated` equals `--color-error`
 * there by design, and light's own pill wash is already `transparent`.
 * `failed` (Automation runs, etc.) shares the identical color/bg pair
 * and gets the same fix so the three don't drift back apart.
 */
export function StatusBadge({ status }: { status: string }) {
  const map: Record<string, { color: string; bg: string; label: string }> = {
    success: {
      color: "var(--color-success)",
      bg: "var(--pill-wash-success)",
      label: "Success",
    },
    error: {
      color: "var(--color-error-on-elevated)",
      bg: "var(--pill-wash-error)",
      label: "Error",
    },
    rbac_denied: {
      color: "var(--color-error-on-elevated)",
      bg: "var(--pill-wash-error)",
      label: "RBAC Denied",
    },
    skill_unavailable: {
      color: "var(--color-accent-text)",
      bg: "color-mix(in srgb, var(--color-warm-authority) 15%, transparent)",
      label: "Skill Unavailable",
    },
    policy_blocked: {
      color: "var(--color-accent-text)",
      bg: "color-mix(in srgb, var(--color-warm-authority) 15%, transparent)",
      label: "Policy Blocked",
    },
    clarification_requested: {
      color: "var(--color-accent-text)",
      bg: "color-mix(in srgb, var(--color-warm-authority) 15%, transparent)",
      label: "Clarification",
    },
    confirmed: {
      color: "var(--color-success)",
      bg: "var(--pill-wash-success)",
      label: "Confirmed",
    },
    rejected: {
      color: "var(--color-text-secondary)",
      bg: "color-mix(in srgb, var(--color-text-primary) 6%, transparent)",
      label: "Rejected",
    },
    failed: {
      color: "var(--color-error-on-elevated)",
      bg: "var(--pill-wash-error)",
      label: "Failed",
    },
    pending: {
      color: "var(--color-accent-text)",
      bg: "color-mix(in srgb, var(--color-warm-authority) 15%, transparent)",
      label: "Pending",
    },
  };
  const s = map[status] ?? {
    color: "var(--color-text-secondary)",
    bg: "color-mix(in srgb, var(--color-text-primary) 6%, transparent)",
    label: status,
  };
  return (
    <span
      className="inline-flex items-center gap-1.5 rounded-none px-2.5 py-1 text-xs font-medium uppercase tracking-wider"
      style={{ color: s.color, background: s.bg }}
    >
      <span className="h-1.5 w-1.5 rounded-full" style={{ background: s.color }} />
      {s.label}
    </span>
  );
}
