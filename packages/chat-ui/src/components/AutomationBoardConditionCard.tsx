import type { AutomationPathOut, BlockedWriteTool } from "@collhive/types";
import { resolvePathTone } from "../automationBoardLogic";
import AutomationBoardBlockedMarker from "./AutomationBoardBlockedMarker";
import AutomationBoardIssueMarker from "./AutomationBoardIssueMarker";
import AutomationBoardLoopChip from "./AutomationBoardLoopChip";

interface Props {
  title: string;
  /** `{left_ref} {operator} {right}` from the step's own params. */
  expression: string;
  /** This condition step's own outcome rows (`paths.filter(p => p.condition_step_id === step.id)`). */
  outcomes: AutomationPathOut[];
  isSelected: boolean;
  pathColor: string | null;
  isInLoop: boolean;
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
 * The condition card — the
 * logic surface + mono expression + one outcome chip per branch. Renders
 * in the CHECK column for every `role === "condition"` step.
 */
export default function AutomationBoardConditionCard({
  title,
  expression,
  outcomes,
  isSelected,
  pathColor,
  isInLoop,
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
          : "1px solid var(--color-composer-logic-border)",
        borderRadius: 0,
        background: isSelected
          ? "var(--color-composer-logic-surface-selected)"
          : "var(--color-composer-logic-surface)",
        boxShadow: isSelected ? "0 0 0 3px var(--color-composer-accent-wash-08)" : "none",
        display: "flex",
        flexDirection: "column",
        gap: 8,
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

      {expression && (
        <span
          style={{
            fontFamily: "var(--font-composer-mono)",
            fontSize: 10.5,
            color: "var(--color-composer-text-muted)",
          }}
        >
          {expression}
        </span>
      )}

      {outcomes.length > 0 && (
        <div style={{ display: "flex", flexDirection: "column", gap: 5 }}>
          {outcomes.map((outcome) => {
            const tone = resolvePathTone(outcome.color);
            return (
              <span
                key={outcome.id}
                style={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 6,
                  padding: "5px 8px",
                  borderRadius: 0,
                  background: tone.chipBackground,
                }}
              >
                <span
                  style={{
                    width: 8,
                    height: 8,
                    borderRadius: 0,
                    background: tone.swatch,
                    flexShrink: 0,
                  }}
                />
                <span
                  style={{
                    fontFamily: "var(--font-composer-mono)",
                    fontSize: 10.5,
                    color: tone.text,
                  }}
                >
                  {outcome.outcome_key} → {outcome.name}
                </span>
              </span>
            );
          })}
        </div>
      )}

      {isInLoop && <AutomationBoardLoopChip />}
      {isBlocked && <AutomationBoardBlockedMarker tools={blockedTools} />}
    </button>
  );
}
