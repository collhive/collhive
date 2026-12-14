"use client";

import { newId } from "@collhive/chat-ui";
import { Plus, Trash2 } from "lucide-react";

export type ParamRow = {
  _id: string;
  name: string;
  type: "string" | "number" | "boolean";
  required: boolean;
  description: string;
};

export type ParameterSchema = {
  properties: Record<string, { type: string; description?: string }>;
  required: string[];
};

/** Parse an existing parameter_schema JSONB object back into rows for editing. */
export function parseSchemaToRows(schema: Record<string, unknown> | null | undefined): ParamRow[] {
  if (!schema || typeof schema !== "object") return [];
  const props = schema.properties as
    | Record<string, { type?: string; description?: string }>
    | undefined;
  if (!props || typeof props !== "object") return [];
  const required = Array.isArray(schema.required) ? (schema.required as string[]) : [];
  return Object.entries(props).map(([name, def]) => ({
    _id: newId(),
    name,
    type: (def.type as ParamRow["type"]) || "string",
    required: required.includes(name),
    description: def.description ?? "",
  }));
}

/** Convert rows to the {properties, required} schema shape. */
export function buildSchemaFromRows(rows: ParamRow[]): ParameterSchema {
  const properties: ParameterSchema["properties"] = {};
  const required: string[] = [];
  for (const row of rows) {
    if (!row.name.trim()) continue;
    const def: { type: string; description?: string } = { type: row.type };
    if (row.description.trim()) def.description = row.description.trim();
    properties[row.name.trim()] = def;
    if (row.required) required.push(row.name.trim());
  }
  return { properties, required };
}

const labelClass = "mb-1 block text-xs font-semibold uppercase tracking-wider";
const labelStyle = { color: "var(--color-text-muted)" };
const inputClass =
  "w-full rounded-none px-2.5 py-1.5 text-sm text-[var(--color-text-primary)] outline-none";
const inputStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
  border: "1px solid var(--color-border-dark)",
};
const selectClass =
  "w-full rounded-none px-2.5 py-1.5 text-sm text-[var(--color-text-primary)] outline-none";
const selectStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 6%, transparent)",
  border: "1px solid var(--color-border-dark)",
};

export function ParameterSchemaBuilder({
  rows,
  onChange,
}: {
  rows: ParamRow[];
  onChange: (rows: ParamRow[]) => void;
}) {
  function addRow() {
    onChange([
      ...rows,
      { _id: newId(), name: "", type: "string", required: false, description: "" },
    ]);
  }

  function removeRow(id: string) {
    onChange(rows.filter((r) => r._id !== id));
  }

  function updateRow(id: string, patch: Partial<ParamRow>) {
    onChange(rows.map((r) => (r._id === id ? { ...r, ...patch } : r)));
  }

  return (
    <div>
      <div className="mb-2 flex items-center justify-between">
        <span className={labelClass} style={labelStyle}>
          Parameter Schema
        </span>
        <button
          type="button"
          onClick={addRow}
          data-agent-id="btn-add-parameter"
          className="flex items-center gap-1 rounded-none px-2 py-1 text-xs transition-colors"
          style={{
            background: "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)",
            color: "var(--color-accent-text)",
          }}
        >
          <Plus size={11} /> Add parameter
        </button>
      </div>

      {rows.length === 0 ? (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          No parameters defined. Click &quot;Add parameter&quot; to add one.
        </p>
      ) : (
        <div className="space-y-3">
          {rows.map((row, i) => (
            <div
              key={row._id}
              data-testid="param-row"
              className="rounded-none border p-3"
              style={{
                background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
                borderColor: "var(--color-border-dark)",
              }}
            >
              <div className="grid grid-cols-2 gap-2">
                <div>
                  <label className={labelClass} style={labelStyle} htmlFor={`param-name-${i}`}>
                    Name
                  </label>
                  <input
                    id={`param-name-${i}`}
                    data-agent-id={`param-name-${i}`}
                    className={inputClass}
                    style={inputStyle}
                    value={row.name}
                    onChange={(e) => updateRow(row._id, { name: e.target.value })}
                    placeholder="param_name"
                  />
                </div>
                <div>
                  <label className={labelClass} style={labelStyle} htmlFor={`param-type-${i}`}>
                    Type
                  </label>
                  <select
                    id={`param-type-${i}`}
                    data-agent-id={`param-type-${i}`}
                    className={selectClass}
                    style={selectStyle}
                    value={row.type}
                    onChange={(e) =>
                      updateRow(row._id, { type: e.target.value as ParamRow["type"] })
                    }
                  >
                    <option value="string">string</option>
                    <option value="number">number</option>
                    <option value="boolean">boolean</option>
                  </select>
                </div>
              </div>

              <div className="mt-2">
                <label className={labelClass} style={labelStyle} htmlFor={`param-description-${i}`}>
                  Description
                </label>
                <input
                  id={`param-description-${i}`}
                  data-agent-id={`param-description-${i}`}
                  className={inputClass}
                  style={inputStyle}
                  value={row.description}
                  onChange={(e) => updateRow(row._id, { description: e.target.value })}
                  placeholder="Optional description"
                />
              </div>

              <div className="mt-2 flex items-center justify-between">
                <label className="flex cursor-pointer items-center gap-2 text-sm">
                  <input
                    type="checkbox"
                    data-agent-id={`param-required-${i}`}
                    checked={row.required}
                    onChange={(e) => updateRow(row._id, { required: e.target.checked })}
                    className="h-3.5 w-3.5"
                  />
                  <span style={{ color: "var(--color-text-secondary)" }}>Required</span>
                </label>
                <button
                  type="button"
                  onClick={() => removeRow(row._id)}
                  data-agent-id={`btn-remove-parameter-${i}`}
                  className="rounded-none p-1 transition-colors"
                  style={{ color: "var(--color-error)" }}
                  aria-label="Remove parameter"
                >
                  <Trash2 size={13} />
                </button>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
