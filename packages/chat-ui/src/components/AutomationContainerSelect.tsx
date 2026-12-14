import type { AutomationBlockOut, AutomationEdgeOut, AutomationStepOut } from "@collhive/types";
import { X } from "lucide-react";
import { stepTitle } from "../automationBoardLogic";

interface Props {
  step: AutomationStepOut;
  /** The draft's for_each steps — the select's option set. */
  loopSteps: AutomationStepOut[];
  blockById: Map<string, AutomationBlockOut>;
  /** Personal skill id -> display name, so a personal-skill step reads as its skill. */
  personalSkillNames?: ReadonlyMap<string, string>;
  disabled: boolean;
  onSetContainer: (stepId: string, containerId: string | null) => void;
  /** The most recent container-change drop notice, if this step's own move produced one. */
  droppedEdges: AutomationEdgeOut[] | null;
  steps: AutomationStepOut[];
  /** Dismisses the notice (`clearContainerChangeNotice` was exported but never wired to any control). */
  onDismissNotice: () => void;
}

const labelStyle: React.CSSProperties = {
  fontSize: 9,
  fontFamily: "var(--font-composer-mono)",
  fontWeight: 500,
  letterSpacing: "0.14em",
  color: "var(--color-composer-text-faint)",
  textTransform: "uppercase",
};

const selectStyle: React.CSSProperties = {
  width: "100%",
  background: "var(--color-composer-field)",
  border: "1px solid var(--color-composer-border)",
  borderRadius: 0,
  padding: "9px 11px",
  fontSize: 12.5,
  color: "var(--color-composer-text)",
  outline: "none",
  fontFamily: "var(--font-composer-sans)",
  boxSizing: "border-box",
};

/**
 * Container assignment (the container exclusion lands here): a
 * "inside loop: [none | <for_each step>]" select on a non-trigger,
 * non-condition, non-for_each step. Sets `container_step_id` via
 * `setStepContainer`, which itself drops any edge the fan-in eligibility
 * rule no longer permits after the move — this component just renders that
 * outcome as an inline note (never silently), resolving the dropped
 * edges' step ids to display names via `blockById`.
 */
export default function AutomationContainerSelect({
  step,
  loopSteps,
  blockById,
  personalSkillNames,
  disabled,
  onSetContainer,
  droppedEdges,
  steps,
  onDismissNotice,
}: Props) {
  function labelFor(stepId: string): string {
    const s = steps.find((x) => x.id === stepId);
    if (!s) return "…";
    return stepTitle(s, blockById, personalSkillNames);
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
      <label htmlFor="step-container" style={labelStyle}>
        Inside loop
      </label>
      <select
        id="step-container"
        value={step.container_step_id ?? ""}
        disabled={disabled}
        onChange={(e) => onSetContainer(step.id, e.target.value === "" ? null : e.target.value)}
        style={{ ...selectStyle, cursor: disabled ? "default" : "pointer" }}
      >
        <option value="">None</option>
        {loopSteps.map((loop) => (
          <option key={loop.id} value={loop.id}>
            {stepTitle(loop, blockById, personalSkillNames)}
          </option>
        ))}
      </select>
      {droppedEdges && droppedEdges.length > 0 && (
        <div style={{ display: "flex", alignItems: "flex-start", gap: 6 }}>
          <span
            role="status"
            style={{
              flex: 1,
              fontFamily: "var(--font-composer-mono)",
              fontSize: 10.5,
              lineHeight: 1.5,
              // The composer's own danger-text token — was the core `--color-attention`, an orange
              // outside the composer surface's palette (the handoff's
              // §Design Tokens has no orange; the issues panel's own
              // warning color is this token).
              color: "var(--color-composer-danger-text)",
            }}
          >
            Removed {droppedEdges.length} connection{droppedEdges.length === 1 ? "" : "s"} that no
            longer fit:{" "}
            {droppedEdges
              .map((e) => `${labelFor(e.from_step_id)} → ${labelFor(e.to_step_id)}`)
              .join(", ")}
          </span>
          <button
            type="button"
            onClick={onDismissNotice}
            aria-label="Dismiss"
            style={{
              flexShrink: 0,
              background: "none",
              border: "none",
              padding: 0,
              fontSize: 12,
              color: "var(--color-composer-text-faint)",
              cursor: "pointer",
              lineHeight: 1,
            }}
          >
            <X size={12} aria-hidden="true" />
          </button>
        </div>
      )}
    </div>
  );
}
