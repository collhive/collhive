import { ChevronRight, Plus } from "lucide-react";
import { type ReactNode, useId, useState } from "react";

/**
 * A collapsible section of the Workforce persona card (Tools
 * Skills / Recent runs / History): a chevron button in the section header
 * (`aria-expanded` + `aria-controls`) over a list that stays mounted and is
 * hidden with `hidden`, so `aria-controls` always points at a real element.
 * The caller owns the state (and where it is remembered); the header shows
 * the count so a collapsed section still says what it holds.
 *
 * An optional `action` is a small **+** button, right-aligned in
 * the header row. It is a SEPARATE button from the toggle (so clicking it never
 * collapses or expands the section), always visible (not hover-only: that fails
 * on touch) and named by `action.label`.
 */
interface Props {
  label: string;
  /** Shown after the label; omitted while unknown. */
  count?: number;
  /** Quieter text after the label, e.g. "invoke with /". */
  hint?: string;
  expanded: boolean;
  onToggle: () => void;
  /** A "+" button in the header row: `label` is its accessible name. */
  action?: { label: string; onClick: () => void };
  /** Prefix of the `data-testid`s: `<id>`, `<id>-toggle`, `<id>-list`, `<id>-action`. */
  testId: string;
  children: ReactNode;
}

export default function WorkforceCollapsibleSection({
  label,
  count,
  hint,
  expanded,
  onToggle,
  action,
  testId,
  children,
}: Props) {
  const listId = useId();
  const [focusRing, setFocusRing] = useState(false);

  // Decided on focus AND on key-up: a click focuses without a ring, but a
  // Space/Enter afterwards makes the focus keyboard-driven (Chromium).
  function updateRing(el: HTMLElement) {
    try {
      setFocusRing(el.matches(":focus-visible"));
    } catch {
      setFocusRing(true);
    }
  }

  return (
    <div data-testid={testId}>
      <div style={{ marginTop: 12, display: "flex", alignItems: "center", gap: 4 }}>
        <button
          type="button"
          onClick={onToggle}
          aria-expanded={expanded}
          aria-controls={listId}
          data-testid={`${testId}-toggle`}
          onFocus={(e) => updateRing(e.currentTarget)}
          onKeyUp={(e) => updateRing(e.currentTarget)}
          onBlur={() => setFocusRing(false)}
          style={{
            padding: "0 4px",
            display: "flex",
            alignItems: "center",
            gap: 4,
            fontSize: 9.5,
            fontWeight: 600,
            letterSpacing: "0.08em",
            color: "var(--color-text-secondary)",
            textTransform: "uppercase",
            background: "none",
            border: "none",
            cursor: "pointer",
            fontFamily: "inherit",
            outline: focusRing ? "2px solid var(--color-accent-text)" : "none",
            outlineOffset: 1,
          }}
        >
          <span
            aria-hidden="true"
            style={{
              display: "inline-block",
              transform: expanded ? "rotate(90deg)" : "none",
              transition: "transform 0.12s",
            }}
          >
            <ChevronRight size={12} aria-hidden="true" />
          </span>
          {label}
          {count !== undefined && (
            <span style={{ textTransform: "none", letterSpacing: 0, fontWeight: 400 }}>
              · {count}
            </span>
          )}
          {hint && (
            <span style={{ textTransform: "none", letterSpacing: 0, fontWeight: 400 }}>
              · {hint}
            </span>
          )}
        </button>
        {action && (
          <button
            type="button"
            onClick={action.onClick}
            aria-label={action.label}
            title={action.label}
            data-testid={`${testId}-action`}
            style={{
              marginLeft: "auto",
              width: 20,
              height: 20,
              padding: 0,
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              color: "var(--color-text-secondary)",
              background: "none",
              border: "none",
              cursor: "pointer",
              fontFamily: "inherit",
            }}
          >
            <Plus size={14} aria-hidden="true" />
          </button>
        )}
      </div>
      <div
        id={listId}
        hidden={!expanded}
        data-testid={`${testId}-list`}
        style={{
          display: expanded ? "flex" : "none",
          flexDirection: "column",
          gap: 3,
          marginTop: 4,
        }}
      >
        {children}
      </div>
    </div>
  );
}
