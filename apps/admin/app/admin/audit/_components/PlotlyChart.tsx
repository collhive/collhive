"use client";

import { colors } from "@collhive/brand/colors";
import { Loader2 } from "lucide-react";
import type Plotly from "plotly.js-dist-min";
import { useEffect, useRef, useState } from "react";

export type ChartType = "line" | "area" | "bar" | "pie" | "stacked-bar" | "heatmap" | "kpi";

export interface PlotlyTrace {
  name?: string;
  x?: unknown[];
  y?: unknown[];
  z?: unknown[][];
  type: string;
  mode?: string;
  fill?: string;
  stackgroup?: string;
  text?: string[];
  textinfo?: string;
  labels?: unknown[];
  values?: unknown[];
}

export interface PlotlyChartSpec {
  chartType: ChartType;
  traces: PlotlyTrace[];
  xLabel?: string;
  yLabel?: string;
  title?: string;
}

interface PlotlyChartProps {
  spec: PlotlyChartSpec;
  kpiValue?: string | number;
  kpiLabel?: string;
}

// Dark-theme palette derived from @collhive/brand tokens
const PLOTLY_LAYOUT = {
  paper_bgcolor: colors.slate,
  plot_bgcolor: colors.ink,
  font: {
    color: colors.textSecondary,
    family: "Inter, system-ui, sans-serif",
    size: 12,
  },
  colorway: [
    colors.warmAuthority,
    colors.info,
    colors.success,
    colors.attention,
    colors.traceClarify,
    colors.traceTool,
    colors.debug,
    colors.error,
  ],
  xaxis: {
    gridcolor: "rgba(255,255,255,0.06)",
    linecolor: "rgba(255,255,255,0.1)",
    tickcolor: "rgba(255,255,255,0.1)",
    zerolinecolor: "rgba(255,255,255,0.1)",
  },
  yaxis: {
    gridcolor: "rgba(255,255,255,0.06)",
    linecolor: "rgba(255,255,255,0.1)",
    tickcolor: "rgba(255,255,255,0.1)",
    zerolinecolor: "rgba(255,255,255,0.1)",
  },
  legend: {
    bgcolor: "rgba(255,255,255,0.04)",
    bordercolor: "rgba(255,255,255,0.1)",
    borderwidth: 1,
  },
  margin: { l: 52, r: 20, t: 32, b: 52 },
};

const PLOTLY_CONFIG: Partial<Plotly.Config> = {
  responsive: true,
  displaylogo: false,
  modeBarButtonsToRemove: ["lasso2d", "select2d"] as Plotly.ModeBarDefaultButtons[],
};

export function PlotlyChart({ spec, kpiValue, kpiLabel }: PlotlyChartProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    if (spec.chartType === "kpi") {
      setLoading(false);
      return;
    }
    const el = containerRef.current;
    if (!el) return;

    let cancelled = false;

    (async () => {
      const Plotly = (await import("plotly.js-dist-min")).default;
      if (cancelled || !containerRef.current) return;

      const layout = {
        ...PLOTLY_LAYOUT,
        xaxis: {
          ...PLOTLY_LAYOUT.xaxis,
          title: spec.xLabel
            ? { text: spec.xLabel, font: { color: colors.textSecondary } }
            : undefined,
        },
        yaxis: {
          ...PLOTLY_LAYOUT.yaxis,
          title: spec.yLabel
            ? { text: spec.yLabel, font: { color: colors.textSecondary } }
            : undefined,
        },
        title: spec.title
          ? { text: spec.title, font: { color: colors.textPrimary, size: 14 } }
          : undefined,
        // Heatmap needs a colorscale
        ...(spec.chartType === "heatmap"
          ? {
              coloraxis: {
                colorscale: [
                  [0, colors.ink],
                  [1, colors.warmAuthority],
                ],
              },
            }
          : {}),
      };

      // Convert our normalized traces to Plotly-compatible data
      const data = spec.traces.map((t) => {
        const base: Record<string, unknown> = { ...t };
        if (t.type === "scatter" && t.fill === "tozeroy") {
          base.line = { color: colors.warmAuthority };
          base.fillcolor = "color-mix(in srgb, var(--color-warm-authority) 15%, transparent)";
        }
        if (t.type === "bar") {
          base.marker = { color: colors.warmAuthority };
        }
        if (t.type === "heatmap") {
          base.coloraxis = "coloraxis";
          base.colorscale = [
            [0, colors.ink],
            [1, colors.warmAuthority],
          ];
          base.showscale = true;
        }
        if (t.type === "pie") {
          base.marker = {
            colors: PLOTLY_LAYOUT.colorway,
          };
        }
        return base;
      });

      await Plotly.react(containerRef.current, data as never, layout as never, PLOTLY_CONFIG);
      setLoading(false);

      const el2 = containerRef.current;
      return () => {
        if (el2) Plotly.purge(el2);
      };
    })();

    return () => {
      cancelled = true;
    };
  }, [spec]);

  if (spec.chartType === "kpi") {
    return (
      <div
        className="flex flex-col items-center justify-center rounded-none border py-12"
        style={{
          background: "rgba(255,255,255,0.02)",
          borderColor: "var(--color-border-dark)",
        }}
      >
        <span
          className="font-mono text-5xl font-bold"
          style={{ color: "var(--color-accent-text)" }}
        >
          {kpiValue ?? "—"}
        </span>
        {kpiLabel && (
          <span className="mt-2 text-sm" style={{ color: "var(--color-text-secondary)" }}>
            {kpiLabel}
          </span>
        )}
      </div>
    );
  }

  return (
    <div className="relative min-h-[340px]">
      {loading && (
        <div className="absolute inset-0 flex items-center justify-center">
          <Loader2
            size={22}
            className="animate-spin"
            style={{ color: "var(--color-text-muted)" }}
          />
        </div>
      )}
      <div ref={containerRef} style={{ width: "100%", minHeight: "340px" }} />
    </div>
  );
}
