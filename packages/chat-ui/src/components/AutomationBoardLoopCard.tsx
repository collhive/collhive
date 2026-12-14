import type { BlockedWriteTool } from "@collhive/types";
import AutomationBoardBlockedMarker from "./AutomationBoardBlockedMarker";
import AutomationBoardIssueMarker from "./AutomationBoardIssueMarker";

interface Props {
  title: string;
  /** `list_ref` from the step's own params, e.g. "{overdue}". */
  listRef: string;
  /** The effective per-run cap — `computeLoopCap()`. */
  maxItems: number;
  isSelected: boolean;
  pathColor: string | null;
  isBlocked: boolean;
  /** The tools behind `isBlocked` (`AutomationStepOut.blocked_write_tools`). */
  blockedTools?: BlockedWriteTool[];
  /** True when the last failed save's validation issues named this step (`step_id` card pinning). */
  hasIssue?: boolean;
  /** True when the client-side draft-validation pass found no live inbound path from a trigger. */
  unreachable?: boolean;
  onSelect: () => void;
}

/**
 * The `for_each` loop card (the loop card itself sits in the CHECK
 * column carrying the "for each {list_ref} · max N" line; its BODY cards
 * render separately, in their own natural role columns, each tagged with
 * an `AutomationBoardLoopChip`).
 */
export default function AutomationBoardLoopCard({
  title,
  listRef,
  maxItems,
  isSelected,
  pathColor,
  isBlocked,
  blockedTools,
  hasIssue = false,
  unreachable = false,
  onSelect,
}: Props) {
  const showIssue = hasIssue || unreachable;
  return (
    <button
      type="button"
      data-automation-board-card="true"
      onClick={(e) => {
        e.stopPropagation();
        onSelect();
      }}
      style={{
        textAlign: "left",
        cursor: "pointer",
        padding: "11px 12px",
        border: isSelected
          ? "1.5px solid var(--color-composer-accent)"
          : "1px solid var(--color-composer-border)",
        borderRadius: 0,
        background: isSelected
          ? "var(--color-composer-card-selected)"
          : "var(--color-composer-card)",
        boxShadow: isSelected ? "0 0 0 3px var(--color-composer-accent-wash-08)" : "none",
        display: "flex",
        flexDirection: "column",
        width: "100%",
        // See AutomationBoardCard.tsx for why this must be a spread, not a
        // plain `borderLeft: pathColor ? ... : undefined` key.
        ...(pathColor ? { borderLeft: `3px solid ${pathColor}` } : {}),
      }}
    >
      <span
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 8,
        }}
      >
        <span
          style={{
            fontFamily: "var(--font-composer-sans)",
            fontSize: 12.5,
            lineHeight: 1.3,
            fontWeight: 500,
            color: "var(--color-composer-text)",
          }}
        >
          {title}
        </span>
        {showIssue && (
          <AutomationBoardIssueMarker label={hasIssue ? undefined : "Not connected to a trigger"} />
        )}
      </span>
      <span
        style={{
          marginTop: 5,
          fontFamily: "var(--font-composer-mono)",
          fontSize: 10.5,
          lineHeight: 1.5,
          color: "var(--color-composer-text-dim-2)",
          display: "flex",
          alignItems: "center",
          gap: 4,
          flexWrap: "wrap",
        }}
      >
        for each
        <span
          style={{
            padding: "1px 5px",
            borderRadius: 0,
            background: "var(--color-composer-accent-wash-16)",
            color: "var(--color-composer-accent-text)",
          }}
        >
          {listRef || "…"}
        </span>
        · max {maxItems}
      </span>
      {isBlocked && <AutomationBoardBlockedMarker tools={blockedTools} />}
    </button>
  );
}
