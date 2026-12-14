"use client";

import type { ManualChartType } from "./chartSpec";
import type { ChartType } from "./PlotlyChart";

const OPTIONS: { value: ManualChartType; label: string }[] = [
  { value: "auto", label: "Auto" },
  { value: "kpi", label: "KPI" },
  { value: "line", label: "Line" },
  { value: "area", label: "Area" },
  { value: "bar", label: "Bar" },
  { value: "pie", label: "Pie" },
  { value: "stacked-bar", label: "Stacked Bar" },
  { value: "heatmap", label: "Heatmap" },
];

interface ChartTypeSelectorProps {
  value: ManualChartType;
  resolved: ChartType;
  onChange: (v: ManualChartType) => void;
}

export function ChartTypeSelector({ value, resolved, onChange }: ChartTypeSelectorProps) {
  return (
    <div className="flex items-center gap-2">
      <span
        className="text-xs font-semibold uppercase tracking-wider"
        style={{ color: "var(--color-text-muted)" }}
      >
        Chart
      </span>
      <select
        value={value}
        onChange={(e) => onChange(e.target.value as ManualChartType)}
        className="rounded-none border px-3 py-1.5 text-sm outline-none"
        style={{
          background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
          borderColor: "var(--color-border-dark)",
          color: "var(--color-text-primary)",
        }}
        aria-label="Chart type"
      >
        {OPTIONS.map((o) => (
          <option
            key={o.value}
            value={o.value}
            style={{ background: "var(--color-surface-elevated)" }}
          >
            {o.value === "auto" ? `Auto (${resolved})` : o.label}
          </option>
        ))}
      </select>
    </div>
  );
}
