"use client";

import type {
  StatBucket,
  StatDimension,
  StatMetric,
  StatsFilter,
  StatsQuery,
} from "@collhive/types";
import { Plus } from "lucide-react";
import { useCallback } from "react";
import { FilterRow } from "./FilterRow";

export type TimePreset = "24h" | "7d" | "30d" | "90d" | "custom";

export interface QueryPanelState {
  metric: StatMetric;
  dimensions: StatDimension[];
  filters: StatsFilter[];
  timePreset: TimePreset;
  customStart: string;
  customEnd: string;
  bucket: StatBucket;
}

const METRIC_LABELS: Record<StatMetric, string> = {
  count: "Count",
  distinct_users: "Distinct Users",
  distinct_conversations: "Distinct Conversations",
  success_rate: "Success Rate",
  error_rate: "Error Rate",
  denied_rate: "Denied Rate",
  avg_latency: "Avg Latency",
  p50_latency: "P50 Latency",
  p95_latency: "P95 Latency",
  p99_latency: "P99 Latency",
  sum_input_tokens: "Total Input Tokens",
  avg_input_tokens: "Avg Input Tokens",
  sum_output_tokens: "Total Output Tokens",
  avg_output_tokens: "Avg Output Tokens",
  sum_total_tokens: "Total Tokens",
  avg_requests_per_turn: "Avg Requests/Turn",
  // The estimated cost (USD) from each turn's stored cost snapshot.
  sum_cost_usd: "Estimated Cost (≈ USD)",
  count_cost_partial: "Turns with a partial cost",
};

const ALL_METRICS: StatMetric[] = [
  "count",
  "distinct_users",
  "distinct_conversations",
  "success_rate",
  "error_rate",
  "denied_rate",
  "avg_latency",
  "p50_latency",
  "p95_latency",
  "p99_latency",
  "sum_input_tokens",
  "avg_input_tokens",
  "sum_output_tokens",
  "avg_output_tokens",
  "sum_total_tokens",
  "avg_requests_per_turn",
  "sum_cost_usd",
  "count_cost_partial",
];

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
  // The model each call of a turn ran on (count, token and cost metrics only).
  model: "Model (per call)",
};

const ALL_DIMENSIONS: StatDimension[] = [
  "time",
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
  "model",
];

const BUCKET_LABELS: Record<StatBucket, string> = {
  hour: "Hourly",
  day: "Daily",
  week: "Weekly",
  month: "Monthly",
};

const ALL_BUCKETS: StatBucket[] = ["hour", "day", "week", "month"];

const TIME_PRESETS: { value: TimePreset; label: string }[] = [
  { value: "24h", label: "Last 24 h" },
  { value: "7d", label: "Last 7 d" },
  { value: "30d", label: "Last 30 d" },
  { value: "90d", label: "Last 90 d" },
  { value: "custom", label: "Custom…" },
];

/** Resolve a preset to a {start,end} ISO pair (UTC) */
export function presetToTimeRange(
  preset: TimePreset,
  customStart: string,
  customEnd: string
): { start: string; end: string } {
  const now = new Date();
  const end = now.toISOString();
  if (preset === "24h") {
    const s = new Date(now.getTime() - 24 * 60 * 60 * 1000);
    return { start: s.toISOString(), end };
  }
  if (preset === "7d") {
    const s = new Date(now.getTime() - 7 * 24 * 60 * 60 * 1000);
    return { start: s.toISOString(), end };
  }
  if (preset === "30d") {
    const s = new Date(now.getTime() - 30 * 24 * 60 * 60 * 1000);
    return { start: s.toISOString(), end };
  }
  if (preset === "90d") {
    const s = new Date(now.getTime() - 90 * 24 * 60 * 60 * 1000);
    return { start: s.toISOString(), end };
  }
  // custom
  return {
    start: customStart ? new Date(customStart).toISOString() : new Date(0).toISOString(),
    end: customEnd ? new Date(customEnd).toISOString() : end,
  };
}

/** Build a StatsQuery from panel state */
export function buildQuery(state: QueryPanelState): StatsQuery {
  const time_range = presetToTimeRange(state.timePreset, state.customStart, state.customEnd);
  return {
    metric: state.metric,
    dimensions: state.dimensions.length > 0 ? state.dimensions : [],
    filters: state.filters.length > 0 ? state.filters : [],
    time_range,
    bucket: state.bucket,
  };
}

interface ExplorerQueryPanelProps {
  state: QueryPanelState;
  onChange: (state: QueryPanelState) => void;
  onRun: () => void;
  loading: boolean;
}

const selectBase = "rounded-none border px-3 py-2 text-sm outline-none transition-colors";
const selectStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
  borderColor: "var(--color-border-dark)",
  color: "var(--color-text-primary)",
};

export function ExplorerQueryPanel({ state, onChange, onRun, loading }: ExplorerQueryPanelProps) {
  const setMetric = useCallback(
    (metric: StatMetric) => onChange({ ...state, metric }),
    [state, onChange]
  );

  const setDimension = useCallback(
    (index: number, dim: StatDimension | "") => {
      const next = [...state.dimensions];
      if (dim === "") {
        next.splice(index, 1);
      } else {
        next[index] = dim as StatDimension;
      }
      onChange({ ...state, dimensions: next.slice(0, 2) });
    },
    [state, onChange]
  );

  const addFilter = useCallback(() => {
    onChange({
      ...state,
      filters: [
        ...state.filters,
        { field: "status" as StatDimension, op: "eq" as const, value: "" },
      ],
    });
  }, [state, onChange]);

  const updateFilter = useCallback(
    (index: number, filter: StatsFilter) => {
      const next = [...state.filters];
      next[index] = filter;
      onChange({ ...state, filters: next });
    },
    [state, onChange]
  );

  const removeFilter = useCallback(
    (index: number) => {
      const next = state.filters.filter((_, i) => i !== index);
      onChange({ ...state, filters: next });
    },
    [state, onChange]
  );

  const dim0 = state.dimensions[0];
  const dim1 = state.dimensions[1];
  const hasDim0 = dim0 !== undefined;
  const availableForDim1 = ALL_DIMENSIONS.filter((d) => d !== dim0);

  return (
    <div
      className="rounded-none border p-5"
      style={{
        background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
        borderColor: "var(--color-border-dark)",
      }}
    >
      <div className="grid gap-5 sm:grid-cols-2 lg:grid-cols-3">
        {/* Metric */}
        <div className="flex flex-col gap-1.5">
          <label
            htmlFor="explorer-metric"
            className="text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Metric
          </label>
          <select
            id="explorer-metric"
            value={state.metric}
            onChange={(e) => setMetric(e.target.value as StatMetric)}
            className={selectBase}
            style={selectStyle}
            aria-label="Metric"
          >
            {ALL_METRICS.map((m) => (
              <option key={m} value={m} style={{ background: "var(--color-surface-elevated)" }}>
                {METRIC_LABELS[m]}
              </option>
            ))}
          </select>
        </div>

        {/* Group by 1 */}
        <div className="flex flex-col gap-1.5">
          <label
            htmlFor="explorer-dim0"
            className="text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Group by
          </label>
          <select
            id="explorer-dim0"
            value={dim0 ?? ""}
            onChange={(e) => setDimension(0, e.target.value as StatDimension | "")}
            className={selectBase}
            style={selectStyle}
            aria-label="Group by (first dimension)"
          >
            <option value="" style={{ background: "var(--color-surface-elevated)" }}>
              — none —
            </option>
            {ALL_DIMENSIONS.map((d) => (
              <option key={d} value={d} style={{ background: "var(--color-surface-elevated)" }}>
                {DIMENSION_LABELS[d]}
              </option>
            ))}
          </select>
        </div>

        {/* Group by 2 */}
        <div className="flex flex-col gap-1.5">
          <label
            htmlFor="explorer-dim1"
            className="text-xs font-semibold uppercase tracking-wider"
            style={{
              color: "var(--color-text-muted)",
              opacity: hasDim0 ? 1 : 0.4,
            }}
          >
            Then by
          </label>
          <select
            id="explorer-dim1"
            value={dim1 ?? ""}
            onChange={(e) => setDimension(1, e.target.value as StatDimension | "")}
            className={selectBase}
            style={selectStyle}
            disabled={!hasDim0}
            aria-label="Group by (second dimension)"
          >
            <option value="" style={{ background: "var(--color-surface-elevated)" }}>
              — none —
            </option>
            {availableForDim1.map((d) => (
              <option key={d} value={d} style={{ background: "var(--color-surface-elevated)" }}>
                {DIMENSION_LABELS[d]}
              </option>
            ))}
          </select>
        </div>

        {/* Time range */}
        <div className="flex flex-col gap-1.5">
          <label
            htmlFor="explorer-time-preset"
            className="text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Time Range
          </label>
          <select
            id="explorer-time-preset"
            value={state.timePreset}
            onChange={(e) => onChange({ ...state, timePreset: e.target.value as TimePreset })}
            className={selectBase}
            style={selectStyle}
            aria-label="Time range preset"
          >
            {TIME_PRESETS.map((p) => (
              <option
                key={p.value}
                value={p.value}
                style={{ background: "var(--color-surface-elevated)" }}
              >
                {p.label}
              </option>
            ))}
          </select>
          {state.timePreset === "custom" && (
            <div className="flex gap-2">
              <input
                type="datetime-local"
                value={state.customStart}
                onChange={(e) => onChange({ ...state, customStart: e.target.value })}
                className="flex-1 rounded-none border px-2 py-1.5 text-sm text-[var(--color-text-primary)] outline-none"
                style={{
                  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
                  borderColor: "var(--color-border-dark)",
                }}
                aria-label="Start date"
              />
              <input
                type="datetime-local"
                value={state.customEnd}
                onChange={(e) => onChange({ ...state, customEnd: e.target.value })}
                className="flex-1 rounded-none border px-2 py-1.5 text-sm text-[var(--color-text-primary)] outline-none"
                style={{
                  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
                  borderColor: "var(--color-border-dark)",
                }}
                aria-label="End date"
              />
            </div>
          )}
        </div>

        {/* Bucket */}
        <div className="flex flex-col gap-1.5">
          <label
            htmlFor="explorer-bucket"
            className="text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Granularity
          </label>
          <select
            id="explorer-bucket"
            value={state.bucket}
            onChange={(e) => onChange({ ...state, bucket: e.target.value as StatBucket })}
            className={selectBase}
            style={selectStyle}
            aria-label="Bucket granularity"
          >
            {ALL_BUCKETS.map((b) => (
              <option key={b} value={b} style={{ background: "var(--color-surface-elevated)" }}>
                {BUCKET_LABELS[b]}
              </option>
            ))}
          </select>
        </div>
      </div>

      {/* Filters */}
      {state.filters.length > 0 && (
        <div className="mt-4 flex flex-col gap-2">
          <span
            className="text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Filters
          </span>
          {state.filters.map((f, i) => (
            <FilterRow
              // field+op+value uniquely identifies a filter row for rendering purposes
              key={`${f.field}-${f.op}-${String(f.value)}`}
              filter={f}
              onChange={(updated) => updateFilter(i, updated)}
              onRemove={() => removeFilter(i)}
            />
          ))}
        </div>
      )}

      {/* Footer: add filter + run */}
      <div className="mt-5 flex items-center justify-between">
        <button
          type="button"
          onClick={addFilter}
          className="flex items-center gap-1.5 text-xs"
          style={{ color: "var(--color-text-secondary)" }}
        >
          <Plus size={13} />
          Add filter
        </button>

        <button
          type="button"
          onClick={onRun}
          disabled={loading}
          className="rounded-none px-5 py-2 text-sm font-semibold transition-colors disabled:opacity-60"
          style={{
            background: "color-mix(in srgb, var(--color-warm-authority) 15%, transparent)",
            color: "var(--color-accent-text)",
            border: "1px solid color-mix(in srgb, var(--color-warm-authority) 25%, transparent)",
          }}
        >
          {loading ? "Running…" : "Run Query"}
        </button>
      </div>
    </div>
  );
}
