import type { StatsResult } from "@collhive/types";
import type { ChartType, PlotlyChartSpec, PlotlyTrace } from "./PlotlyChart";

export type ManualChartType = ChartType | "auto";

/**
 * Infer the best chart type from the query dimensions.
 *
 * Rules:
 *  0 dims (KPI scalar)  → "kpi"
 *  1 dim = "time"       → "line" (area variant, fill=tozeroy)
 *  1 categorical dim    → "bar"
 *  2 dims               → "stacked-bar" if second is categorical; "heatmap" if both are strings
 */
export function inferChartType(columns: string[]): ChartType {
  // First column is always the metric (or the first dimension if grouped)
  const dimCount = columns.length - 1; // columns = [dim0?, dim1?, metric]

  if (dimCount <= 0) return "kpi";

  const firstDim = columns[0];
  if (dimCount === 1) {
    return firstDim === "time" ? "area" : "bar";
  }

  // 2 dims
  const secondDim = columns[1];
  if (firstDim === "time" || secondDim === "time") {
    return "stacked-bar";
  }
  return "heatmap";
}

/** Resolve "auto" to the inferred type */
export function resolveChartType(manual: ManualChartType, columns: string[]): ChartType {
  if (manual !== "auto") return manual;
  return inferChartType(columns);
}

/**
 * Convert a StatsResult to a PlotlyChartSpec for the given chart type.
 *
 * Column layout (from backend):
 *  - 0 dims:  [metric]
 *  - 1 dim:   [dim0, metric]
 *  - 2 dims:  [dim0, dim1, metric]
 */
export function buildChartSpec(result: StatsResult, chartType: ChartType): PlotlyChartSpec {
  const { columns, rows } = result;

  if (chartType === "kpi" || columns.length === 0) {
    return { chartType: "kpi", traces: [] };
  }

  const metricCol = columns[columns.length - 1];

  // ── 1 dimension ─────────────────────────────────────────────────────────────
  if (columns.length === 2) {
    const dimCol = columns[0];
    const xValues = rows.map((r) => r[0]);
    // The API sends decimals (a cost, an average) as strings.
    const yValues = rows.map((r) => (typeof r[1] === "string" ? Number(r[1]) : r[1]));

    if (chartType === "pie") {
      const trace: PlotlyTrace = {
        type: "pie",
        labels: xValues,
        values: yValues,
        textinfo: "label+percent",
      };
      return { chartType: "pie", traces: [trace], title: metricCol };
    }

    if (chartType === "area") {
      const trace: PlotlyTrace = {
        type: "scatter",
        mode: "lines",
        fill: "tozeroy",
        x: xValues,
        y: yValues,
        name: metricCol,
      };
      return {
        chartType: "area",
        traces: [trace],
        xLabel: dimCol,
        yLabel: metricCol,
      };
    }

    // bar (default for 1-dim categorical)
    const trace: PlotlyTrace = {
      type: "bar",
      x: xValues,
      y: yValues,
      name: metricCol,
    };
    return {
      chartType: "bar",
      traces: [trace],
      xLabel: dimCol,
      yLabel: metricCol,
    };
  }

  // ── 2 dimensions ─────────────────────────────────────────────────────────────
  if (columns.length === 3) {
    const dim0Col = columns[0];
    const dim1Col = columns[1];

    if (chartType === "heatmap") {
      // Build pivot: unique x = dim0 values, unique y = dim1 values, z = metric
      const xSet = [...new Set(rows.map((r) => String(r[0])))];
      const ySet = [...new Set(rows.map((r) => String(r[1])))];
      const zMatrix: number[][] = ySet.map(() => new Array(xSet.length).fill(0));

      for (const row of rows) {
        const xi = xSet.indexOf(String(row[0]));
        const yi = ySet.indexOf(String(row[1]));
        if (xi >= 0 && yi >= 0) {
          zMatrix[yi][xi] = Number(row[2]) || 0;
        }
      }

      const trace: PlotlyTrace = {
        type: "heatmap",
        x: xSet,
        y: ySet,
        z: zMatrix,
        name: metricCol,
      };
      return {
        chartType: "heatmap",
        traces: [trace],
        xLabel: dim0Col,
        yLabel: dim1Col,
      };
    }

    // stacked-bar: group by dim0 on x-axis, series = unique dim1 values
    const uniqueDim1 = [...new Set(rows.map((r) => String(r[1])))];
    const uniqueDim0 = [...new Set(rows.map((r) => String(r[0])))];

    const traces: PlotlyTrace[] = uniqueDim1.map((d1Val) => {
      const yVals = uniqueDim0.map((d0Val) => {
        const found = rows.find((r) => String(r[0]) === d0Val && String(r[1]) === d1Val);
        return found ? Number(found[2]) : 0;
      });
      return {
        type: "bar",
        name: d1Val,
        x: uniqueDim0,
        y: yVals,
        stackgroup: "one",
      };
    });

    return {
      chartType: "stacked-bar",
      traces,
      xLabel: dim0Col,
      yLabel: metricCol,
    };
  }

  // Fallback — shouldn't happen with 0–2 dims
  return { chartType: "kpi", traces: [] };
}
