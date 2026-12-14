import type { AutomationBlockOut, AutomationEdgeOut, AutomationStepOut } from "@collhive/types";
import { Check } from "lucide-react";
import { computeFanInEligibility, personalStepTitle } from "../automationBoardLogic";

interface Props {
  targetStepId: string;
  steps: AutomationStepOut[];
  edges: AutomationEdgeOut[];
  blockById: Map<string, AutomationBlockOut>;
  /** Personal skill id -> display name, so a personal-skill source reads as its skill. */
  personalSkillNames?: ReadonlyMap<string, string>;
  disabled: boolean;
  onAddEdge: (fromId: string, toId: string) => void;
  onRemoveEdge: (edge: AutomationEdgeOut) => void;
}

const labelStyle: React.CSSProperties = {
  fontSize: 9,
  fontFamily: "var(--font-composer-mono)",
  fontWeight: 500,
  letterSpacing: "0.14em",
  color: "var(--color-composer-text-faint)",
  textTransform: "uppercase",
};

/**
 * The fan-in editor ("the surviving core of superseded
 * `2e`"): a checkbox list of every OTHER step in the draft, checked when a
 * live edge already connects it to `targetStepId`. Toggling on adds a
 * PLAIN draft edge (`addEdge`); toggling off removes whichever edge(s)
 * currently connect that source to the target (`removeEdge` — labelling,
 * if any, is a separate concern owned by the branch editor). Ineligible
 * sources (self, a descendant — cycle prevention, or the wrong side of a
 * loop boundary — `computeFanInEligibility`) render shown-but-disabled,
 * the "teaches ordering" pattern `AutomationReferenceHints` already
 * establishes, rather than being hidden outright.
 *
 * Ticked-row treatment + teach-line: a checked row gets the
 * accent border/wash and a custom 13px check box (native `<input
 * type="checkbox">` kept underneath, visually hidden, for real
 * accessibility/keyboard semantics — only its box art is custom); the
 * teach-line the record itself calls out as the concept's core.
 */
export default function AutomationFanInEditor({
  targetStepId,
  steps,
  edges,
  blockById,
  personalSkillNames,
  disabled,
  onAddEdge,
  onRemoveEdge,
}: Props) {
  const eligibility = computeFanInEligibility(steps, edges, targetStepId);
  const candidates = steps.filter((s) => s.id !== targetStepId);
  if (candidates.length === 0) return null;

  function inboundEdgesFrom(sourceId: string): AutomationEdgeOut[] {
    return edges.filter((e) => e.from_step_id === sourceId && e.to_step_id === targetStepId);
  }

  function handleToggle(sourceId: string, checked: boolean) {
    if (checked) {
      onAddEdge(sourceId, targetStepId);
      return;
    }
    for (const edge of inboundEdgesFrom(sourceId)) onRemoveEdge(edge);
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
      <span style={labelStyle}>Receives from</span>
      <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
        {candidates.map((candidate) => {
          const title =
            personalStepTitle(candidate, personalSkillNames) ??
            blockById.get(candidate.block_id)?.display_name ??
            `${candidate.role} step`;
          const checked = inboundEdgesFrom(candidate.id).length > 0;
          const eligible = eligibility.get(candidate.id) ?? false;
          const isDisabled = disabled || (!eligible && !checked);
          return (
            <label
              key={candidate.id}
              style={{
                display: "flex",
                alignItems: "center",
                gap: 9,
                padding: "8px 10px",
                border: `1px solid ${checked ? "var(--color-composer-accent-border)" : "var(--color-composer-border)"}`,
                borderRadius: 0,
                background: checked
                  ? "var(--color-composer-accent-wash-07)"
                  : "var(--color-composer-field)",
                fontSize: 11.5,
                color: checked
                  ? "var(--color-composer-text-secondary)"
                  : eligible
                    ? "var(--color-composer-text)"
                    : "var(--color-composer-text-ghost)",
                cursor: isDisabled ? "not-allowed" : "pointer",
                opacity: eligible || checked ? 1 : 0.6,
              }}
              title={
                eligible
                  ? undefined
                  : "Not eligible — would create a cycle or cross a loop boundary."
              }
            >
              <span style={{ position: "relative", width: 13, height: 13, flexShrink: 0 }}>
                <input
                  type="checkbox"
                  checked={checked}
                  disabled={isDisabled}
                  onChange={(e) => handleToggle(candidate.id, e.target.checked)}
                  style={{
                    position: "absolute",
                    inset: 0,
                    margin: 0,
                    opacity: 0,
                    cursor: isDisabled ? "not-allowed" : "pointer",
                  }}
                />
                <span
                  aria-hidden="true"
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    width: 13,
                    height: 13,
                    borderRadius: 0,
                    background: checked ? "var(--color-composer-accent-wash-20)" : "transparent",
                    border: checked ? "none" : "1px solid var(--color-composer-border-strong)",
                    fontFamily: "var(--font-composer-mono)",
                    fontSize: 9,
                    fontWeight: 600,
                    lineHeight: "13px",
                    color: "var(--color-composer-accent-text)",
                  }}
                >
                  {checked ? <Check size={10} strokeWidth={2.5} aria-hidden="true" /> : null}
                </span>
              </span>
              {title}
            </label>
          );
        })}
      </div>
      <span
        style={{
          fontFamily: "var(--font-composer-mono)",
          fontSize: 10,
          lineHeight: 1.5,
          color: "var(--color-composer-text-ghost)",
        }}
      >
        Ticking two steps merges their output into one message.
      </span>
    </div>
  );
}
