"use client";

import type { StatsResult } from "@collhive/types";
import { Loader2 } from "lucide-react";
import dynamic from "next/dynamic";
import { useState } from "react";
import { useClient } from "@/lib/client";
import { ChartTypeSelector } from "./ChartTypeSelector";
import { buildChartSpec, type ManualChartType, resolveChartType } from "./chartSpec";
import { buildQuery, ExplorerQueryPanel, type QueryPanelState } from "./ExplorerQueryPanel";
import { StatsTable } from "./StatsTable";

// Lazy-load PlotlyChart so plotly.js-dist-min (~1MB) is a separate chunk
// and is NOT included in the initial bundle, and NOT loaded on the table-only path.
const PlotlyChart = dynamic(
  () => import("./PlotlyChart").then((m) => ({ default: m.PlotlyChart })),
  {
    ssr: false,
    loading: () => (
      <div className="flex h-40 items-center justify-center">
        <Loader2 size={22} className="animate-spin" style={{ color: "var(--color-text-muted)" }} />
      </div>
    ),
  }
);

const DEFAULT_STATE: QueryPanelState = {
  metric: "count",
  dimensions: [],
  filters: [],
  timePreset: "7d",
  customStart: "",
  customEnd: "",
  bucket: "day",
};

export function ExplorerTab() {
  const client = useClient();

  const [panelState, setPanelState] = useState<QueryPanelState>(DEFAULT_STATE);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<StatsResult | null>(null);
  const [showChart, setShowChart] = useState(true);
  const [manualChartType, setManualChartType] = useState<ManualChartType>("auto");

  const runQuery = async () => {
    setLoading(true);
    setError(null);
    try {
      const q = buildQuery(panelState);
      const res = await client.admin.queryAuditStats(q);
      setResult(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Query failed");
    } finally {
      setLoading(false);
    }
  };

  const resolvedChartType = result ? resolveChartType(manualChartType, result.columns) : "kpi";

  const chartSpec =
    result && resolvedChartType !== "kpi"
      ? buildChartSpec(result, resolvedChartType)
      : result
        ? buildChartSpec(result, resolvedChartType)
        : null;

  const kpiValue =
    result && result.rows.length > 0 && result.columns.length === 1
      ? String(result.rows[0][0] ?? "")
      : undefined;

  return (
    <div className="flex flex-col gap-6">
      <ExplorerQueryPanel
        state={panelState}
        onChange={setPanelState}
        onRun={runQuery}
        loading={loading}
      />

      {error && (
        <p
          className="rounded-none border px-4 py-3 text-sm"
          style={{
            color: "var(--color-error)",
            borderColor: "color-mix(in srgb, var(--color-error) 30%, transparent)",
            background: "color-mix(in srgb, var(--color-error) 6%, transparent)",
          }}
        >
          {error}
        </p>
      )}

      {loading && (
        <div className="flex h-32 items-center justify-center">
          <Loader2
            size={24}
            className="animate-spin"
            style={{ color: "var(--color-text-muted)" }}
          />
        </div>
      )}

      {result && !loading && (
        <div className="flex flex-col gap-6">
          {/* View toggle + chart type picker */}
          <div className="flex items-center justify-between">
            <div
              className="flex gap-1 rounded-none border p-1"
              style={{
                background: "color-mix(in srgb, var(--color-text-primary) 3%, transparent)",
                borderColor: "var(--color-border-dark)",
                width: "fit-content",
              }}
            >
              <button
                type="button"
                onClick={() => setShowChart(true)}
                className="rounded-none px-4 py-1.5 text-sm font-medium transition-colors"
                style={{
                  background: showChart
                    ? "color-mix(in srgb, var(--color-warm-authority) 12%, transparent)"
                    : "transparent",
                  color: showChart ? "var(--color-accent-text)" : "var(--color-text-secondary)",
                }}
              >
                Chart
              </button>
              <button
                type="button"
                onClick={() => setShowChart(false)}
                className="rounded-none px-4 py-1.5 text-sm font-medium transition-colors"
                style={{
                  background: !showChart
                    ? "color-mix(in srgb, var(--color-warm-authority) 12%, transparent)"
                    : "transparent",
                  color: !showChart ? "var(--color-accent-text)" : "var(--color-text-secondary)",
                }}
              >
                Table
              </button>
            </div>

            {showChart && (
              <ChartTypeSelector
                value={manualChartType}
                resolved={resolvedChartType}
                onChange={setManualChartType}
              />
            )}
          </div>

          {/* Chart view */}
          {showChart && chartSpec && (
            <div
              className="rounded-none border p-4"
              style={{
                background: "color-mix(in srgb, var(--color-text-primary) 1%, transparent)",
                borderColor: "var(--color-border-dark)",
              }}
            >
              <PlotlyChart spec={chartSpec} kpiValue={kpiValue} kpiLabel={panelState.metric} />
            </div>
          )}

          {/* Table view (always available) */}
          {!showChart && <StatsTable result={result} />}

          {/* When in chart view, show table underneath collapsed */}
          {showChart && resolvedChartType !== "kpi" && (
            <details>
              <summary
                className="cursor-pointer text-xs"
                style={{ color: "var(--color-text-muted)" }}
              >
                Show raw table
              </summary>
              <div className="mt-3">
                <StatsTable result={result} />
              </div>
            </details>
          )}
        </div>
      )}
    </div>
  );
}
