export interface ComposerAlertBannerAction {
  label: string;
  onClick: () => void;
  /**
   * `outline` — a bordered, unfilled button in the banner's own danger
   * tone (e.g. "Confirm and retry", a lone "Reload"). `neutral` — the
   * plain "Cancel" half of a two-action confirm. `filled` — the
   * accent-filled destructive CTA (e.g. the confirming "Reload").
   * Defaults to `outline`.
   */
  variant?: "outline" | "neutral" | "filled";
}

const baseButtonStyle: React.CSSProperties = {
  padding: "5px 10px",
  fontFamily: "var(--font-composer-sans)",
  fontSize: 11,
  cursor: "pointer",
};

const variantStyle: Record<
  NonNullable<ComposerAlertBannerAction["variant"]>,
  React.CSSProperties
> = {
  outline: {
    border: "1px solid var(--color-composer-danger-border)",
    background: "none",
    color: "var(--color-composer-danger-text)",
  },
  neutral: {
    border: "1px solid var(--color-composer-border)",
    background: "none",
    color: "var(--color-composer-text-secondary)",
  },
  filled: {
    border: "none",
    background: "var(--color-composer-danger)",
    fontWeight: 600,
    color: "var(--color-composer-danger-ink)",
  },
};

/**
 * The composer's single-row danger banner shape —
 * `AutomationGraphComposer`'s
 * `confirm_required` banner, the plain `conflict` banner, and its
 * `confirmingReload` variant were three inline copies of the same
 * message-plus-action-buttons row (~17 identical lines each, jscpd
 * self-clones). Deliberately narrower than a generic "alert" component:
 * every caller here is the SAME danger tone in the SAME row layout — the
 * column-layout discard-confirm banner (a different shape entirely) and
 * the plain, unboxed "other" error text stay bespoke in the caller.
 */
export default function ComposerAlertBanner({
  message,
  actions,
}: {
  message: string;
  actions?: ComposerAlertBannerAction[];
}) {
  return (
    <div
      role="alert"
      style={{
        display: "flex",
        alignItems: "center",
        gap: 10,
        padding: "11px 12px",
        border: "1px solid var(--color-composer-danger-border)",
        background: "var(--color-composer-danger-wash-09)",
        fontFamily: "var(--font-composer-mono)",
        fontSize: 10.5,
        color: "var(--color-composer-danger-text)",
      }}
    >
      <span style={{ flex: 1 }}>{message}</span>
      {actions && actions.length > 0 && (
        <div style={{ display: "flex", gap: 8, flexShrink: 0 }}>
          {actions.map((action) => (
            <button
              key={action.label}
              type="button"
              onClick={action.onClick}
              style={{ ...baseButtonStyle, ...variantStyle[action.variant ?? "outline"] }}
            >
              {action.label}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
