/**
 * The generic `parameter_schema`-driven field renderer (spec,
 * "Generic renderer" — originally extracted from the since-retired
 * `NewAutomationForm`'s field-from-schema code, not rewritten,
 * so it kept rendering every param identically). Sole consumer as of epic
 * `AutomationStepConfigPanel` (edit-time), which
 * passes the same `{properties, required}` shape straight off an
 * `AutomationBlockOut.parameter_schema`.
 *
 * Deliberately narrow (matches the pre-extraction behaviour byte-for-byte):
 * every declared param renders as one text input, keyed by its schema
 * `title`/description (see `SchemaParamField`). No type-specific widgets
 * (number/boolean/enum) — that scope was never built earlier and the
 * SPEC special-cases the fields that actually need one (condition's
 * operator select, for_each's numeric item_cap) outside this component
 * instead of teaching this one every JSON-Schema type.
 */
import SchemaParamField, { type SchemaParamFieldRegistration } from "./SchemaParamField";

export interface ParamSchemaShape {
  properties?: Record<string, Record<string, unknown>>;
  required?: string[];
}

interface Props {
  schema: ParamSchemaShape | null | undefined;
  /** Current param values, keyed by schema property name — always strings (matches the pre-extraction `NewAutomationForm` behaviour; params round-trip as strings). */
  values: Record<string, string>;
  onChange: (key: string, value: string) => void;
  disabled?: boolean;
  /**
   * Field-addressable error messages (422 pinning), keyed by
   * schema property name. Absent/omitted keys render no error.
   */
  fieldErrors?: Record<string, string>;
  /**
   * Lets a caller (the config panel) track which field is
   * focused and reach its DOM node, so a reference-hint chip can insert a
   * token at the real cursor position. `NewAutomationForm` omits this
   * entirely (it has no hint chips).
   */
  registerField?: (key: string) => SchemaParamFieldRegistration;
}

/**
 * Renders one text field per `schema.properties` entry (spec
 * "Honest scope note" — these are the ONLY params an ai_step's
 * `prompt_template` substitutes; there is no separate free-form instruction
 * field). Shows "this block has no settings" when the schema declares zero
 * properties.
 */
export default function SchemaParamFields({
  schema,
  values,
  onChange,
  disabled = false,
  fieldErrors,
  registerField,
}: Props) {
  const properties = schema?.properties ?? {};
  const entries = Object.entries(properties);

  if (entries.length === 0) {
    return (
      <div
        style={{
          fontFamily: "var(--font-mono)",
          fontSize: 11,
          color: "var(--color-composer-text-dim-2)",
        }}
      >
        This block has no settings.
      </div>
    );
  }

  return (
    <>
      {entries.map(([key, propSchema]) => (
        <SchemaParamField
          key={key}
          paramKey={key}
          propSchema={propSchema}
          value={values[key] ?? ""}
          onChange={(val) => onChange(key, val)}
          disabled={disabled}
          error={fieldErrors?.[key]}
          registration={registerField?.(key)}
        />
      ))}
    </>
  );
}
