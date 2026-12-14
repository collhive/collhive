import type {
  AutomationBlockOut,
  AutomationEdgeOut,
  AutomationPathOut,
  AutomationStepOut,
} from "@collhive/types";
import { computeBranchRows, stepTitle } from "../automationBoardLogic";

interface Props {
  conditionStepId: string;
  /** The draft's own edges (only this condition's outgoing ones are read). */
  edges: AutomationEdgeOut[];
  /** This condition step's own outcome rows (already filtered by the caller, same convention as `AutomationConditionConfigFields`). */
  paths: AutomationPathOut[];
  /** The draft's own steps — resolves each chip's target step to a display name. */
  steps: AutomationStepOut[];
  blockById: Map<string, AutomationBlockOut>;
  /** Personal skill id -> display name, so a personal-skill step reads as its skill. */
  personalSkillNames?: ReadonlyMap<string, string>;
  disabled: boolean;
  onSetEdgeOutcome: (edge: AutomationEdgeOut, outcomeKey: string | null) => void;
}

const rowLabelStyle: React.CSSProperties = {
  fontSize: 9,
  fontFamily: "var(--font-composer-mono)",
  fontWeight: 500,
  letterSpacing: "0.14em",
  color: "var(--color-composer-text-faint)",
  textTransform: "uppercase",
};

const selectStyle: React.CSSProperties = {
  background: "var(--color-composer-field)",
  border: "1px solid var(--color-composer-border)",
  borderRadius: 0,
  padding: "3px 6px",
  fontSize: 10.5,
  fontFamily: "var(--font-composer-mono)",
  color: "var(--color-composer-text)",
};

function chipLabel(
  targetStepId: string,
  steps: AutomationStepOut[],
  blockById: Map<string, AutomationBlockOut>,
  personalSkillNames?: ReadonlyMap<string, string>
): string {
  const target = steps.find((s) => s.id === targetStepId);
  if (!target) return "…";
  return stepTitle(target, blockById, personalSkillNames);
}

/**
 * The branch editor — the per-outcome
 * assignment view extending the condition's config panel with a new
 * section below its params/existing-paths block. Chips = the condition's
 * current outgoing-edge targets, grouped into three rows ("when yes ->",
 * "when no ->", "always ->") by `computeBranchRows`. Interaction: a small
 * row-select per chip (a native `<select>`) rather than click-to-cycle —
 * chosen for accessibility (native select semantics need no extra ARIA
 * wiring a click-to-cycle control would). The "no" row renders only when
 * this condition's false path exists (the false-branch toggle governs that).
 */
export default function AutomationBranchEditor({
  conditionStepId,
  edges,
  paths,
  steps,
  blockById,
  personalSkillNames,
  disabled,
  onSetEdgeOutcome,
}: Props) {
  const yesPath = paths.find((p) => p.condition_step_id === conditionStepId && p.when === "true");
  const noPath = paths.find((p) => p.condition_step_id === conditionStepId && p.when === "false");
  const rows = computeBranchRows(conditionStepId, edges, paths);

  if (rows.yes.length === 0 && rows.no.length === 0 && rows.always.length === 0) {
    return null; // nothing outgoing yet — the fan-in editor on a downstream step is how targets appear
  }

  function rowKeyOf(edge: AutomationEdgeOut): "yes" | "no" | "always" {
    if (yesPath && edge.outcome_key === yesPath.outcome_key) return "yes";
    if (noPath && edge.outcome_key === noPath.outcome_key) return "no";
    return "always";
  }

  function handleRowChange(edge: AutomationEdgeOut, next: "yes" | "no" | "always") {
    if (next === "yes") onSetEdgeOutcome(edge, yesPath?.outcome_key ?? null);
    else if (next === "no") onSetEdgeOutcome(edge, noPath?.outcome_key ?? null);
    else onSetEdgeOutcome(edge, null);
  }

  function renderRow(label: string, chips: AutomationEdgeOut[]) {
    if (chips.length === 0) return null;
    return (
      <div style={{ display: "flex", flexDirection: "column", gap: 5 }}>
        <span style={rowLabelStyle}>{label}</span>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
          {chips.map((edge) => (
            <div
              key={edge.id}
              style={{
                display: "flex",
                alignItems: "center",
                gap: 6,
                padding: "4px 8px",
                border: "1px solid var(--color-composer-border)",
                borderRadius: 0,
                background: "var(--color-composer-card)",
              }}
            >
              <span style={{ fontSize: 11, color: "var(--color-composer-text)" }}>
                {chipLabel(edge.to_step_id, steps, blockById, personalSkillNames)}
              </span>
              <select
                aria-label={`Move ${chipLabel(edge.to_step_id, steps, blockById, personalSkillNames)} to a different branch`}
                value={rowKeyOf(edge)}
                disabled={disabled}
                onChange={(e) => handleRowChange(edge, e.target.value as "yes" | "no" | "always")}
                style={selectStyle}
              >
                <option value="yes">when yes</option>
                {noPath && <option value="no">when no</option>}
                <option value="always">always</option>
              </select>
            </div>
          ))}
        </div>
      </div>
    );
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
      <span style={rowLabelStyle}>Branches</span>
      {renderRow("when yes →", rows.yes)}
      {noPath && renderRow("when no →", rows.no)}
      {renderRow("always →", rows.always)}
    </div>
  );
}
