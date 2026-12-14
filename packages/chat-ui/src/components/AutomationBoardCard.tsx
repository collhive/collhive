import type { BlockedWriteTool } from "@collhive/types";
import AutomationBoardBlockedMarker from "./AutomationBoardBlockedMarker";
import AutomationBoardIssueMarker from "./AutomationBoardIssueMarker";
import AutomationBoardLoopChip from "./AutomationBoardLoopChip";
import PersonalSkillMarker from "./PersonalSkillMarker";

interface Props {
  title: string;
  subtitle: string;
  isSelected: boolean;
  /** Raw stored path color (`AutomationPathOut.color`), or null for no membership. */
  pathColor: string | null;
  /** True when this step's `container_step_id` points at a `for_each` step. */
  isInLoop: boolean;
  /** `AutomationStepOut.blocked_write_tools` is non-empty. */
  isBlocked: boolean;
  /** The tools behind `isBlocked` (`AutomationStepOut.blocked_write_tools`). */
  blockedTools?: BlockedWriteTool[];
  /** A personal-skill step — it follows chat's write rules, so the write list reads "can make changes", not "blocked". */
  personal?: boolean;
  /** Why the issue marker shows, when the step has a standing problem (e.g. its skill was deleted). */
  issueLabel?: string;
  /** True when the last failed save's validation issues named this step (`step_id` card pinning). */
  hasIssue?: boolean;
  /** True when the client-side draft-validation pass found no live inbound path from a trigger. */
  unreachable?: boolean;
  onSelect: () => void;
}

/**
 * The default Board card — used for
 * trigger, action, and delivery steps. Condition and for_each steps render
 * their own bespoke bodies (`AutomationBoardConditionCard`/
 * `AutomationBoardLoopCard`), not this component.
 */
export default function AutomationBoardCard({
  title,
  subtitle,
  isSelected,
  pathColor,
  isInLoop,
  isBlocked,
  blockedTools,
  personal = false,
  issueLabel,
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
        // Spread in, not a plain `undefined` value, so the key is entirely
        // ABSENT from the style object when there's no path membership —
        // explicitly setting borderLeft to undefined resets the composite
        // `border` shorthand's left edge, breaking style.border reads.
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
          <AutomationBoardIssueMarker
            label={hasIssue ? issueLabel : "Not connected to a trigger"}
          />
        )}
      </span>
      {subtitle && (
        <span
          style={{
            marginTop: 5,
            display: "flex",
            alignItems: "center",
            gap: 6,
            fontFamily: "var(--font-composer-mono)",
            fontSize: 10,
            color: "var(--color-composer-text-faint)",
          }}
        >
          {subtitle}
          {personal && <PersonalSkillMarker />}
        </span>
      )}
      {isInLoop && <AutomationBoardLoopChip />}
      {isBlocked && <AutomationBoardBlockedMarker tools={blockedTools} />}
    </button>
  );
}
