/**
 * One field in `SchemaParamFields` — split into its own
 * file per the repo's one-component-per-file rule (`docs/claude-roles/CLAUDE-CODER.md`).
 * Only ever rendered inside `AutomationStepConfigPanel`, so it draws with the
 * composer palette (`--color-composer-*`), which follows the theme.
 */

export interface SchemaParamFieldRegistration {
  /** Attach to the input's `ref` so a hint chip can read/write its cursor selection. */
  ref: (el: HTMLInputElement | null) => void;
  /** Attach to the input's `onFocus` so the panel knows which field is the current insertion target. */
  onFocus: () => void;
}

interface Props {
  paramKey: string;
  propSchema: Record<string, unknown>;
  value: string;
  onChange: (val: string) => void;
  disabled?: boolean;
  error?: string;
  registration?: SchemaParamFieldRegistration;
}

const inputStyle: React.CSSProperties = {
  width: "100%",
  background: "var(--color-composer-field)",
  border: "1px solid var(--color-composer-border)",
  borderRadius: 0,
  padding: "9px 11px",
  fontSize: 12.5,
  color: "var(--color-composer-text)",
  outline: "none",
  fontFamily: "inherit",
  boxSizing: "border-box",
};

const labelStyle: React.CSSProperties = {
  fontSize: 10,
  fontFamily: "var(--font-mono)",
  fontWeight: 500,
  letterSpacing: "0.14em",
  color: "var(--color-composer-text-dim-2)",
  marginBottom: 7,
  display: "block",
  textTransform: "uppercase",
};

const errorStyle: React.CSSProperties = {
  fontSize: 11,
  fontFamily: "var(--font-mono)",
  color: "var(--color-composer-danger-text)",
};

export default function SchemaParamField({
  paramKey,
  propSchema,
  value,
  onChange,
  disabled,
  error,
  registration,
}: Props) {
  // The pre-extraction id scheme, unchanged — `NewAutomationForm`'s existing
  // tests select this field by id (the label carries a nested description
  // span, so `getByLabelText` can't match it exactly), and this component
  // only ever renders one instance of a given key at a time (one open form
  // or panel), so a plain per-key id is safe (no `useId()` needed).
  const inputId = `param-${paramKey}`;
  const label = (propSchema.title as string | undefined) ?? paramKey;
  const description = propSchema.description as string | undefined;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
      <label htmlFor={inputId} style={labelStyle}>
        {label}
        {description && (
          <span
            style={{ color: "var(--color-composer-text-dim-2)", fontWeight: 400, marginLeft: 6 }}
          >
            — {description}
          </span>
        )}
      </label>
      <input
        id={inputId}
        type="text"
        value={value}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value)}
        onFocus={registration?.onFocus}
        ref={registration?.ref}
        placeholder={label}
        style={inputStyle}
      />
      {error && <span style={errorStyle}>{error}</span>}
    </div>
  );
}
