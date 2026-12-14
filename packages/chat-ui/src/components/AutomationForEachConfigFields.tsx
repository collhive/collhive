import type { AutomationBlockOut, AutomationStepOut } from "@collhive/types";
import { computeLoopCap } from "../automationBoardLogic";
import type { SchemaParamFieldRegistration } from "./SchemaParamField";

interface Props {
  step: AutomationStepOut;
  /** For `default_item_cap`/`hard_ceiling` — the backend-exposed read fields. */
  block: AutomationBlockOut | undefined;
  fieldErrors: Record<string, string>;
  disabled: boolean;
  onChangeParams: (params: Record<string, unknown>) => void;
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

const helperStyle: React.CSSProperties = {
  fontFamily: "var(--font-composer-mono)",
  fontSize: 10.5,
  lineHeight: 1.5,
  color: "var(--color-composer-text-dim-2)",
};

/**
 * The `for_each` step's special-cased body (SPEC, item 3) —
 * `list_ref` + `item_cap`, with the block's own `default_item_cap`/
 * `hard_ceiling` shown as helper text and the R-rule effective cap
 * (`computeLoopCap`, the same function the Board's loop card already uses)
 * previewed live as the user types.
 */
export default function AutomationForEachConfigFields({
  step,
  block,
  fieldErrors,
  disabled,
  onChangeParams,
  registerField,
}: Props) {
  const params = (step.params ?? {}) as { list_ref?: unknown; item_cap?: unknown };
  const listRef = typeof params.list_ref === "string" ? params.list_ref : "";
  const itemCap =
    params.item_cap === undefined || params.item_cap === null ? "" : String(params.item_cap);
  const effectiveCap = computeLoopCap(
    params.item_cap,
    block?.default_item_cap,
    block?.hard_ceiling
  );

  return (
    <>
      <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
        {/* "Repeat over" — the mock's label. */}
        <label htmlFor="for-each-list-ref" style={labelStyle}>
          Repeat over
        </label>
        <input
          id="for-each-list-ref"
          type="text"
          value={listRef}
          disabled={disabled}
          onChange={(e) => onChangeParams({ list_ref: e.target.value })}
          onFocus={registerField("list_ref").onFocus}
          ref={registerField("list_ref").ref}
          placeholder="e.g. {trigger.items}"
          style={inputStyle}
        />
        {fieldErrors.list_ref && <span style={errorStyle}>{fieldErrors.list_ref}</span>}
      </div>

      <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
        {/* "Stop after" — the mock's label. */}
        <label htmlFor="for-each-item-cap" style={labelStyle}>
          Stop after
        </label>
        <input
          id="for-each-item-cap"
          type="number"
          min={1}
          value={itemCap}
          disabled={disabled}
          onChange={(e) => onChangeParams({ item_cap: e.target.value })}
          style={{ ...inputStyle, width: "auto" }}
        />
        {fieldErrors.item_cap && <span style={errorStyle}>{fieldErrors.item_cap}</span>}
        <span style={helperStyle}>
          Default cap {block?.default_item_cap ?? 10} · hard ceiling {block?.hard_ceiling ?? 100} ·
          effective cap this run: <strong>{effectiveCap}</strong>
        </span>
        {/* The cost line, using the effective (already
            clamped) cap — mirrors the mock's "25 items ≈ 25 AI calls per
            run." */}
        <span style={helperStyle}>
          {effectiveCap} items ≈ {effectiveCap} AI calls per run.
        </span>
      </div>
    </>
  );
}
