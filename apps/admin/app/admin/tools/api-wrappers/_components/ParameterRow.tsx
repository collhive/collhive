"use client";

import type { OperationParameter } from "@collhive/types";
import { X } from "lucide-react";

const PARAM_IN_OPTIONS: OperationParameter["param_in"][] = ["path", "query", "header", "body"];
const PARAM_TYPES: OperationParameter["type"][] = [
  "string",
  "integer",
  "number",
  "boolean",
  "object",
  "array",
];

const inputCls =
  "w-full rounded-none border bg-transparent px-2 py-1 text-xs text-[var(--color-text-primary)] outline-none placeholder:text-[var(--color-text-muted)]";
const inputStyle = { borderColor: "var(--color-border-dark)" };
const selectStyle = {
  borderColor: "var(--color-border-dark)",
  background: "var(--color-surface-elevated)",
};

export function ParameterRow({
  parameter,
  transport,
  onChange,
  onDelete,
}: {
  parameter: OperationParameter;
  transport: "http" | "cli_subprocess";
  onChange: (updated: OperationParameter) => void;
  onDelete: () => void;
}) {
  function set<K extends keyof OperationParameter>(key: K, value: OperationParameter[K]) {
    onChange({ ...parameter, [key]: value });
  }

  const inOptions =
    transport === "http"
      ? PARAM_IN_OPTIONS
      : (["path", "query"] as OperationParameter["param_in"][]);

  const isCli = transport === "cli_subprocess";
  const isBoolean = parameter.type === "boolean";

  return (
    <tr>
      <td className="py-0.5 pr-2">
        <input
          value={parameter.name}
          onChange={(e) => set("name", e.target.value)}
          placeholder="param_name"
          className={inputCls}
          style={inputStyle}
        />
      </td>
      <td className="py-0.5 pr-2">
        <select
          value={parameter.param_in}
          onChange={(e) => set("param_in", e.target.value as OperationParameter["param_in"])}
          className={`${inputCls} cursor-pointer`}
          style={selectStyle}
        >
          {inOptions.map((opt) => (
            <option key={opt} value={opt}>
              {opt}
            </option>
          ))}
        </select>
      </td>
      <td className="py-0.5 pr-2">
        <select
          value={parameter.type}
          onChange={(e) => set("type", e.target.value as OperationParameter["type"])}
          className={`${inputCls} cursor-pointer`}
          style={selectStyle}
        >
          {PARAM_TYPES.map((t) => (
            <option key={t} value={t}>
              {t}
            </option>
          ))}
        </select>
      </td>
      <td className="py-0.5 pr-2">
        <input
          value={parameter.description}
          onChange={(e) => set("description", e.target.value)}
          placeholder="Optional description"
          className={inputCls}
          style={inputStyle}
        />
      </td>
      <td className="py-0.5 pr-2 text-center">
        <input
          type="checkbox"
          checked={parameter.required}
          onChange={(e) => set("required", e.target.checked)}
          className="cursor-pointer"
        />
      </td>
      {isCli && (
        <td className="py-0.5 pr-2">
          {isBoolean ? (
            <div className="flex flex-col gap-0.5">
              <input
                value={(parameter.argv_when_true ?? []).join(" ")}
                onChange={(e) => set("argv_when_true", e.target.value.split(/\s+/).filter(Boolean))}
                placeholder="--on (true)"
                className={inputCls}
                style={inputStyle}
                title="Tokens appended when true (space-separated)"
              />
              <input
                value={(parameter.argv_when_false ?? []).join(" ")}
                onChange={(e) =>
                  set("argv_when_false", e.target.value.split(/\s+/).filter(Boolean))
                }
                placeholder="--off (false)"
                className={inputCls}
                style={inputStyle}
                title="Tokens appended when false (space-separated)"
              />
            </div>
          ) : (
            <input
              value={parameter.flag ?? ""}
              onChange={(e) => set("flag", e.target.value || undefined)}
              placeholder="--flag"
              className={inputCls}
              style={inputStyle}
              title="CLI flag prepended before the value (e.g. --query)"
            />
          )}
        </td>
      )}
      <td className="py-0.5">
        <button
          type="button"
          onClick={onDelete}
          className="rounded-none p-0.5 transition-colors"
          style={{ color: "var(--color-error)" }}
          aria-label="Remove parameter"
        >
          <X size={12} />
        </button>
      </td>
    </tr>
  );
}
