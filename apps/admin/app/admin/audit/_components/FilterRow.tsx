"use client";

import type { StatDimension, StatFilterOp, StatsFilter } from "@collhive/types";
import { X } from "lucide-react";

const DIMENSION_LABELS: Record<StatDimension, string> = {
  time: "Time",
  user: "User",
  user_role: "User Role",
  // The `skill_group` audit column carries the answering persona's name.
  skill_group: "Persona",
  skill_name: "Skill Name",
  mcp_server: "Tool source",
  mcp_tool: "MCP Tool",
  status: "Status",
  dispatch_via: "Dispatch Via",
  supervisor_model: "Supervisor Model",
  subagent_model: "Subagent Model",
  model: "Model (per call)",
};

const ALL_DIMENSIONS: StatDimension[] = [
  "user",
  "user_role",
  "skill_group",
  "skill_name",
  "mcp_server",
  "mcp_tool",
  "status",
  "dispatch_via",
  "supervisor_model",
  "subagent_model",
];

const OP_LABELS: Record<StatFilterOp, string> = {
  eq: "=",
  in: "in",
  not_in: "not in",
  gt: ">",
  lt: "<",
};

const ALL_OPS: StatFilterOp[] = ["eq", "in", "not_in", "gt", "lt"];

interface FilterRowProps {
  filter: StatsFilter;
  onChange: (filter: StatsFilter) => void;
  onRemove: () => void;
}

const selectStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
  borderColor: "var(--color-border-dark)",
  color: "var(--color-text-primary)",
};

export function FilterRow({ filter, onChange, onRemove }: FilterRowProps) {
  return (
    <div className="flex items-center gap-2">
      <select
        value={filter.field}
        onChange={(e) => onChange({ ...filter, field: e.target.value as StatDimension })}
        className="rounded-none border px-2 py-1.5 text-sm outline-none"
        style={selectStyle}
        aria-label="Filter field"
      >
        {ALL_DIMENSIONS.map((d) => (
          <option key={d} value={d} style={{ background: "var(--color-surface-elevated)" }}>
            {DIMENSION_LABELS[d]}
          </option>
        ))}
      </select>

      <select
        value={filter.op}
        onChange={(e) => onChange({ ...filter, op: e.target.value as StatFilterOp })}
        className="rounded-none border px-2 py-1.5 text-sm outline-none"
        style={selectStyle}
        aria-label="Filter operator"
      >
        {ALL_OPS.map((op) => (
          <option key={op} value={op} style={{ background: "var(--color-surface-elevated)" }}>
            {OP_LABELS[op]}
          </option>
        ))}
      </select>

      <input
        type="text"
        value={String(filter.value ?? "")}
        onChange={(e) => onChange({ ...filter, value: e.target.value })}
        placeholder="value"
        className="rounded-none border px-2 py-1.5 text-sm text-[var(--color-text-primary)] outline-none placeholder:text-[var(--color-text-muted)]"
        style={{
          background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
          borderColor: "var(--color-border-dark)",
          minWidth: "120px",
        }}
        aria-label="Filter value"
      />

      <button
        type="button"
        onClick={onRemove}
        className="rounded-none p-1 transition-colors"
        style={{ color: "var(--color-text-muted)" }}
        aria-label="Remove filter"
      >
        <X size={14} />
      </button>
    </div>
  );
}
