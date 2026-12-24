import { countLabel } from "@collhive/chat-core";
import { LayoutDashboard } from "lucide-react";

interface Props {
  active: boolean;
  /** How many items need the employee; the badge shows only above zero. */
  needsCount: number;
  /** The count is a lower bound (the server cut the list): "200+". */
  countCut?: boolean;
  onOpen: () => void;
}

/** The sidebar's Dashboard entry, above the personas, with its live "Needs you" count. */
export default function DashboardEntry({ active, needsCount, countCut = false, onOpen }: Props) {
  return (
    <button
      type="button"
      data-testid="sidebar-dashboard"
      onClick={onOpen}
      aria-current={active ? "page" : undefined}
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        width: "100%",
        margin: "0 0 6px",
        padding: "8px 10px",
        background: active
          ? "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)"
          : "transparent",
        border: "none",
        borderLeft: active ? "2px solid var(--color-warm-authority)" : "2px solid transparent",
        color: active ? "var(--color-accent-text)" : "var(--color-text-primary)",
        fontFamily: "inherit",
        fontSize: 12.5,
        textAlign: "left",
        cursor: "pointer",
      }}
    >
      <LayoutDashboard size={14} aria-hidden="true" style={{ flexShrink: 0 }} />
      <span style={{ flex: 1, minWidth: 0 }}>Dashboard</span>
      {needsCount > 0 && (
        <span
          data-testid="sidebar-dashboard-badge"
          role="img"
          aria-label={`${countLabel(needsCount, countCut)} ${needsCount === 1 && !countCut ? "item needs" : "items need"} you`}
          style={{
            minWidth: 18,
            padding: "1px 6px",
            textAlign: "center",
            fontSize: 10,
            fontWeight: 600,
            fontFamily: "var(--font-mono)",
            color: "var(--color-on-accent)",
            background: "var(--color-warm-authority)",
          }}
        >
          {countLabel(needsCount, countCut)}
        </span>
      )}
    </button>
  );
}
