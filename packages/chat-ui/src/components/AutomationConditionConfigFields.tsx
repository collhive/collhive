import type {
  AutomationBlockOut,
  AutomationEdgeOut,
  AutomationPathOut,
  AutomationStepOut,
} from "@collhive/types";
import { useState } from "react";
import { AUTOMATION_PATH_COLOR_PALETTE, resolvePathTone } from "../automationBoardLogic";
import AutomationBranchEditor from "./AutomationBranchEditor";
import type { SchemaParamFieldRegistration } from "./SchemaParamField";

interface Props {
  step: AutomationStepOut;
  /** For `condition_operators` — the backend-exposed closed operator set. */
  block: AutomationBlockOut | undefined;
  /** This condition step's own outcome rows (already filtered by the caller, same convention as `AutomationBoardConditionCard`). */
  paths: AutomationPathOut[];
  /** The draft's own steps/edges (the branch editor's chip labels/targets). */
  draftSteps: AutomationStepOut[];
  draftEdges: AutomationEdgeOut[];
  blockById: Map<string, AutomationBlockOut>;
  /** Personal skill id -> display name, so a personal-skill step reads as its skill. */
  personalSkillNames?: ReadonlyMap<string, string>;
  fieldErrors: Record<string, string>;
  disabled: boolean;
  onChangeParams: (params: Record<string, unknown>) => void;
  onChangePath: (pathId: string, updates: { name?: string; color?: string }) => void;
  /** The branch editor — moving a chip between rows. */
  onSetEdgeOutcome: (edge: AutomationEdgeOut, outcomeKey: string | null) => void;
  /** The false-branch toggle "remove" side. */
  onRemovePath: (pathId: string) => void;
  /** The false-branch toggle "restore" side. */
  onAddFalsePath: (conditionStepId: string) => void;
  registerField: (key: string) => SchemaParamFieldRegistration;
}

const labelStyle: React.CSSProperties = {
  fontSize: 9,
  fontFamily: "var(--font-composer-mono)",
  fontWeight: 500,
  letterSpacing: "0.14em",
  color: "var(--color-composer-text-faint)",
  marginBottom: 7,
  display: "block",
  textTransform: "uppercase",
};

const inputStyle: React.CSSProperties = {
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

const errorStyle: React.CSSProperties = {
  fontSize: 11,
  fontFamily: "var(--font-composer-mono)",
  color: "var(--color-composer-danger-text)",
};

/**
 * The condition step's special-cased body (`left_ref`/`operator`/`right`, plus its EXISTING paths as rename/recolor
 * rows; extended with the branch editor and the
 * false-branch remove/restore toggle, both structural
 * ops that live on THIS same panel, below the params: this
 * panel owns the condition's own params + rename/recolor of existing paths,
 * and everything that changes graph structure).
 */
export default function AutomationConditionConfigFields({
  step,
  block,
  paths,
  draftSteps,
  draftEdges,
  blockById,
  personalSkillNames,
  fieldErrors,
  disabled,
  onChangeParams,
  onChangePath,
  onSetEdgeOutcome,
  onRemovePath,
  onAddFalsePath,
  registerField,
}: Props) {
  const params = (step.params ?? {}) as { left_ref?: unknown; operator?: unknown; right?: unknown };
  const leftRef = typeof params.left_ref === "string" ? params.left_ref : "";
  const operator = typeof params.operator === "string" ? params.operator : "";
  const right = typeof params.right === "string" ? params.right : "";
  const operators = block?.condition_operators ?? [];
  const falsePath = paths.find((p) => p.when === "false");
  const [confirmingRemoveFalse, setConfirmingRemoveFalse] = useState(false);

  return (
    <>
      <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
        <label htmlFor="condition-left-ref" style={labelStyle}>
          Value
        </label>
        <input
          id="condition-left-ref"
          type="text"
          value={leftRef}
          disabled={disabled}
          onChange={(e) => onChangeParams({ left_ref: e.target.value })}
          onFocus={registerField("left_ref").onFocus}
          ref={registerField("left_ref").ref}
          placeholder="e.g. {trigger.count}"
          style={inputStyle}
        />
        {fieldErrors.left_ref && <span style={errorStyle}>{fieldErrors.left_ref}</span>}
      </div>

      <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
        <label htmlFor="condition-operator" style={labelStyle}>
          Operator
        </label>
        <select
          id="condition-operator"
          value={operator}
          disabled={disabled}
          onChange={(e) => onChangeParams({ operator: e.target.value })}
          style={{ ...inputStyle, cursor: disabled ? "default" : "pointer" }}
        >
          <option value="" disabled>
            Select an operator…
          </option>
          {operators.map((op) => (
            <option key={op} value={op}>
              {op}
            </option>
          ))}
        </select>
        {fieldErrors.operator && <span style={errorStyle}>{fieldErrors.operator}</span>}
      </div>

      <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
        <label htmlFor="condition-right" style={labelStyle}>
          Compare against
          <span
            style={{ color: "var(--color-composer-text-dim-2)", fontWeight: 400, marginLeft: 6 }}
          >
            — not needed for is_empty/non_empty
          </span>
        </label>
        <input
          id="condition-right"
          type="text"
          value={right}
          disabled={disabled}
          onChange={(e) => onChangeParams({ right: e.target.value })}
          onFocus={registerField("right").onFocus}
          ref={registerField("right").ref}
          placeholder="e.g. 0"
          style={inputStyle}
        />
        {fieldErrors.right && <span style={errorStyle}>{fieldErrors.right}</span>}
      </div>

      {paths.length > 0 && (
        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          <span style={labelStyle}>Outcomes</span>
          {paths.map((path) => {
            const tone = resolvePathTone(path.color);
            return (
              <div
                key={path.id}
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 8,
                  padding: "8px 9px",
                  border: "1px solid var(--color-composer-border)",
                  borderRadius: 0,
                  background: "var(--color-composer-card)",
                }}
              >
                <div style={{ display: "flex", gap: 4, flexShrink: 0 }}>
                  {[...new Set([...AUTOMATION_PATH_COLOR_PALETTE, path.color])].map((swatch) => (
                    <button
                      key={swatch}
                      type="button"
                      disabled={disabled}
                      aria-label={`Set ${path.name} color to ${swatch}`}
                      aria-pressed={swatch === path.color}
                      onClick={() => onChangePath(path.id, { color: swatch })}
                      style={{
                        width: 14,
                        height: 14,
                        borderRadius: 0,
                        background: swatch,
                        border:
                          swatch === path.color
                            ? "2px solid var(--color-composer-text)"
                            : "1px solid var(--color-composer-hairline)",
                        cursor: disabled ? "default" : "pointer",
                        padding: 0,
                      }}
                    />
                  ))}
                </div>
                <input
                  type="text"
                  aria-label={`Rename the ${path.when === "true" ? "yes" : "no"} outcome`}
                  value={path.name}
                  disabled={disabled}
                  onChange={(e) => onChangePath(path.id, { name: e.target.value })}
                  style={{ ...inputStyle, flex: 1, color: tone.text }}
                />
                <span
                  style={{
                    flexShrink: 0,
                    fontFamily: "var(--font-composer-mono)",
                    fontSize: 10,
                    color: "var(--color-composer-text-ghost)",
                  }}
                >
                  when {path.when === "true" ? "yes" : "no"}
                </span>
              </div>
            );
          })}
        </div>
      )}

      {/* False-branch remove/restore: the
          engine's condition is exactly if/else, so "+ Add an outcome"
          reduces to restoring the false branch when it's been removed. */}
      {falsePath ? (
        confirmingRemoveFalse ? (
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              padding: "8px 9px",
              border: "1px solid var(--color-composer-danger-border)",
              borderRadius: 0,
              background: "var(--color-composer-danger-wash-09)",
            }}
          >
            <span style={{ flex: 1, fontSize: 11, color: "var(--color-composer-danger-text)" }}>
              Remove the "{falsePath.name}" branch? Its own edges are dropped.
            </span>
            <button
              type="button"
              onClick={() => setConfirmingRemoveFalse(false)}
              style={{
                padding: "4px 9px",
                border: "1px solid var(--color-composer-border)",
                borderRadius: 0,
                background: "none",
                fontSize: 11,
                color: "var(--color-composer-text-secondary)",
                cursor: "pointer",
              }}
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={() => {
                onRemovePath(falsePath.id);
                setConfirmingRemoveFalse(false);
              }}
              style={{
                padding: "4px 9px",
                border: "none",
                borderRadius: 0,
                background: "var(--color-composer-danger)",
                fontSize: 11,
                fontWeight: 600,
                color: "var(--color-composer-danger-ink)",
                cursor: "pointer",
              }}
            >
              Remove
            </button>
          </div>
        ) : (
          <button
            type="button"
            disabled={disabled}
            onClick={() => setConfirmingRemoveFalse(true)}
            style={{
              alignSelf: "flex-start",
              padding: "5px 10px",
              border: "1px solid var(--color-composer-border)",
              borderRadius: 0,
              background: "none",
              fontFamily: "var(--font-composer-mono)",
              fontSize: 10.5,
              color: "var(--color-composer-text-dim-2)",
              cursor: disabled ? "default" : "pointer",
            }}
          >
            Remove the no branch
          </button>
        )
      ) : (
        <button
          type="button"
          disabled={disabled}
          onClick={() => onAddFalsePath(step.id)}
          style={{
            alignSelf: "flex-start",
            padding: "5px 10px",
            // Dashed, unlike the solid rows.
            border: "1px dashed var(--color-composer-border)",
            borderRadius: 0,
            background: "none",
            fontFamily: "var(--font-composer-mono)",
            fontSize: 10.5,
            color: "var(--color-composer-accent-text)",
            cursor: disabled ? "default" : "pointer",
          }}
        >
          + Add an outcome
        </button>
      )}

      {/* The branch editor — a new
          section below the params/existing-paths block. */}
      <AutomationBranchEditor
        conditionStepId={step.id}
        edges={draftEdges}
        paths={paths}
        steps={draftSteps}
        blockById={blockById}
        personalSkillNames={personalSkillNames}
        disabled={disabled}
        onSetEdgeOutcome={onSetEdgeOutcome}
      />
    </>
  );
}
