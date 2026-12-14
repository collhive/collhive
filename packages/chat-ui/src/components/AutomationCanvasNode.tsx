import type { AutomationPathOut, BlockedWriteTool } from "@collhive/types";
import { resolvePathTone } from "../automationBoardLogic";
import type { CanvasRect } from "../automationCanvasLayout";
import { glyphFor } from "./AutomationBlockPickerRow";
import AutomationBoardBlockedMarker from "./AutomationBoardBlockedMarker";
import AutomationBoardIssueMarker from "./AutomationBoardIssueMarker";

interface Props {
  rect: CanvasRect;
  /** The step's own role (`condition`, `action`, …) — drives the logic-identity styling and the kind glyph. */
  role: string;
  kindLabel: string;
  title: string;
  isSelected: boolean;
  isBlocked: boolean;
  /** The tools behind `isBlocked` (`AutomationStepOut.blocked_write_tools`). */
  blockedTools?: BlockedWriteTool[];
  /** True when the last failed save's validation issues named this step (mirrors `AutomationBoardCard`). */
  hasIssue?: boolean;
  /** True when the client-side draft-validation pass found no live inbound path from a trigger (mirrors `AutomationBoardCard`). */
  unreachable?: boolean;
  /** Raw stored path color (`AutomationPathOut.color`), or null for no membership — same raw-hex-as-border-left convention `AutomationBoardCard`'s own `pathColor` prop uses (every Board card carries this; Canvas nodes carried nothing). */
  pathColor?: string | null;
  /** This condition step's own outcome rows — non-empty only when `role === "condition"`. */
  outcomes?: AutomationPathOut[];
  onSelect: () => void;
}

/**
 * One Canvas node — narrower than a
 * Board card (144-174px; `CANVAS_NODE_WIDTH`), an 8.5px mono kind label
 * above the sans title, selected ring matches the Board's ring math scaled
 * for the smaller node (`0 0 0 4px` vs the Board's `0 0 0
 * 3px`). Reuses the SAME blocked-skill/issue marker components the Board
 * uses (dispatch) rather than redrawing them — `overflow:
 * visible` since a marker can be taller than this node's own fixed layout
 * height without needing the layout algorithm to account for it; a
 * condition's outcome chips (below) can overflow the same way, on the same
 * accepted precedent, rather than growing per-role heights into
 * `computeCanvasLayout`.
 *
 * A `condition` node gets the SAME "logic identity" the Board's own
 * `AutomationBoardConditionCard` uses — logic
 * border/background tokens, the logic-text label color, and its outcome
 * chips — rather than rendering visually indistinguishable from an action
 * node. Every node (not just condition ones) gets the kind glyph
 * (`glyphFor`, shared with the block picker and the config-panel header)
 * and the membership `border-left`, reusing the
 * SAME raw-hex-as-border-left convention and spread-not-undefined pattern
 * `AutomationBoardCard` documents (a plain `borderLeft: undefined` resets
 * the composite `border` shorthand's left edge).
 */
export default function AutomationCanvasNode({
  rect,
  role,
  kindLabel,
  title,
  isSelected,
  isBlocked,
  blockedTools,
  hasIssue = false,
  unreachable = false,
  pathColor = null,
  outcomes = [],
  onSelect,
}: Props) {
  const showIssue = hasIssue || unreachable;
  const isLogic = role === "condition";
  return (
    <button
      type="button"
      data-automation-canvas-node="true"
      onClick={(e) => {
        e.stopPropagation();
        onSelect();
      }}
      style={{
        position: "absolute",
        left: rect.x,
        top: rect.y,
        width: rect.w,
        height: rect.h,
        boxSizing: "border-box",
        overflow: "visible",
        textAlign: "left",
        cursor: "pointer",
        padding: "9px 11px",
        border: isSelected
          ? "1.5px solid var(--color-composer-accent)"
          : isLogic
            ? "1px solid var(--color-composer-logic-border)"
            : "1px solid var(--color-composer-border)",
        borderRadius: 0,
        background: isSelected
          ? isLogic
            ? "var(--color-composer-logic-surface-selected)"
            : "var(--color-composer-card-selected)"
          : isLogic
            ? "var(--color-composer-logic-surface)"
            : "var(--color-composer-card)",
        boxShadow: isSelected ? "0 0 0 4px var(--color-composer-accent-wash-09)" : "none",
        display: "flex",
        flexDirection: "column",
        gap: 3,
        // Spread in, not a plain `undefined` value — see this component's
        // docstring / `AutomationBoardCard.tsx`.
        ...(pathColor ? { borderLeft: `3px solid ${pathColor}` } : {}),
      }}
    >
      <span
        style={{
          display: "flex",
          alignItems: "center",
          gap: 6,
        }}
      >
        {glyphFor(role, isBlocked && !blockedTools?.some((t) => t.approval))}
        <span
          style={{
            flex: 1,
            minWidth: 0,
            fontFamily: "var(--font-composer-mono)",
            fontSize: 8.5,
            fontWeight: 500,
            letterSpacing: "0.13em",
            color: isLogic
              ? "var(--color-composer-logic-text-2)"
              : "var(--color-composer-text-dim)",
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {kindLabel}
        </span>
        {showIssue && (
          <AutomationBoardIssueMarker label={hasIssue ? undefined : "Not connected to a trigger"} />
        )}
      </span>
      <span
        style={{
          fontFamily: "var(--font-composer-sans)",
          fontSize: 12.5,
          lineHeight: 1.3,
          fontWeight: 500,
          color: "var(--color-composer-text)",
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        {title}
      </span>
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
      {isBlocked && <AutomationBoardBlockedMarker tools={blockedTools} />}
    </button>
  );
}
