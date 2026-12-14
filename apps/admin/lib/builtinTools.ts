/**
 * The Built-in tab's settings fields. The server is
 * authoritative (`backend/builtin_tools/*` settings models validate every
 * write); this mirrors the bounds the backend publishes as each tool's
 * `settings_schema`, so the admin sees a problem as they type and Save is held
 * back until it is fixed.
 */

/** A field's label; a setting without an entry here shows its key. */
export const SETTING_LABELS: Record<string, string> = {
  max_file_mb: "Maximum file size (MB)",
};

/** What a setting's field says about itself, from the backend's JSON Schema. */
export interface IntegerSettingSpec {
  key: string;
  label: string;
  min: number;
  max: number;
  description: string | undefined;
}

type SchemaProperty = {
  type?: string;
  minimum?: number;
  maximum?: number;
  description?: string;
};

/** The integer settings a tool's `settings_schema` declares (others are ignored). */
export function integerSettings(
  schema: Record<string, unknown> | null | undefined
): IntegerSettingSpec[] {
  const properties = (schema?.properties ?? {}) as Record<string, SchemaProperty>;
  return Object.entries(properties)
    .filter(([, p]) => p.type === "integer")
    .map(([key, p]) => ({
      key,
      label: SETTING_LABELS[key] ?? key,
      min: p.minimum ?? Number.MIN_SAFE_INTEGER,
      max: p.maximum ?? Number.MAX_SAFE_INTEGER,
      description: p.description,
    }));
}

export function integerRangeMessage(spec: Pick<IntegerSettingSpec, "min" | "max">): string {
  return `Enter a whole number from ${spec.min} to ${spec.max}.`;
}

/** The inline error for a draft value, or `undefined` when it may be saved. */
export function integerSettingError(
  spec: Pick<IntegerSettingSpec, "min" | "max">,
  value: number | null | undefined
): string | undefined {
  if (value == null || !Number.isInteger(value) || value < spec.min || value > spec.max) {
    return integerRangeMessage(spec);
  }
  return undefined;
}

/** The draft value for what the number input holds (`null` while empty). */
export function settingFromInput(text: string): number | null {
  return text.trim() === "" ? null : Number(text);
}
