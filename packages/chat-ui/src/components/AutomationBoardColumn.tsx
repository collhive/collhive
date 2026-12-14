import type { ReactNode } from "react";
import AutomationBoardAddCard from "./AutomationBoardAddCard";

interface Props {
  label: string;
  count: string;
  addLabel: string;
  /** Armed state — the block picker is open, opened from THIS column's "+". */
  armed: boolean;
  /** True while a save is in flight — disables the "+". */
  disabled?: boolean;
  onAddClick: () => void;
  children: ReactNode;
}

/**
 * One Board column — header (stage name + count) then its cards, then the "+"
 * affordance (live).
 */
export default function AutomationBoardColumn({
  label,
  count,
  addLabel,
  armed,
  disabled = false,
  onAddClick,
  children,
}: Props) {
  return (
    <div
      style={{
        background: "var(--color-composer-surface)",
        padding: "14px 14px 20px",
        display: "flex",
        flexDirection: "column",
        gap: 10,
        minWidth: 0,
      }}
    >
      <div style={{ display: "flex", alignItems: "baseline", justifyContent: "space-between" }}>
        <span
          style={{
            fontFamily: "var(--font-composer-mono)",
            fontSize: 9,
            fontWeight: 600,
            letterSpacing: "0.15em",
            color: "var(--color-composer-text-faint)",
          }}
        >
          {label}
        </span>
        <span
          style={{
            fontFamily: "var(--font-composer-mono)",
            fontSize: 10,
            color: "var(--color-composer-text-ghost)",
          }}
        >
          {count}
        </span>
      </div>

      {children}

      <AutomationBoardAddCard
        label={addLabel}
        armed={armed}
        disabled={disabled}
        onClick={onAddClick}
      />
    </div>
  );
}
