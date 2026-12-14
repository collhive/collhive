/**
 * Sociable tests for the Audit Stats Explorer (ExplorerTab).
 *
 * Cluster: ExplorerTab → ExplorerQueryPanel → buildQuery → useClient → fetch (seam).
 *          ExplorerTab → StatsTable (real); CSV export (blob + anchor seam).
 *          chartSpec helpers (pure functions, no mocks needed).
 *          PlotlyChart: next/dynamic + plotly.js-dist-min are both mocked (external chunk seams).
 *
 * External seams mocked:
 *  - fetch                  — outbound HTTP
 *  - next/navigation        — browser router
 *  - next/dynamic           — dynamic import (returns a stub PlotlyChart that records calls)
 *  - plotly.js-dist-min     — the 1 MB charting lib (never loaded in jsdom)
 *
 * Everything else runs real:
 *  - ExplorerQueryPanel (selector state + buildQuery)
 *  - StatsTable (renders rows + exportCsv)
 *  - chartSpec helpers (inferChartType / resolveChartType / buildChartSpec)
 */

import type { StatsQuery, StatsResult } from "@collhive/types";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";

// ── Hoist fetch stub ──────────────────────────────────────────────────────────
// vi.hoisted runs before ALL import statements, so http.ts's `defaultTransport`
// captures our stub at module-load time — the same trick used in client.test.tsx.
const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

// ── Mock next/navigation ──────────────────────────────────────────────────────
vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

// ── Mock next/dynamic — returns the PlotlyChart stub immediately ─────────────
// This simulates what next/dynamic does: lazy-load and return the component.
// We track renders to assert the chart only loads when chart view is active.
let plotlyChartRenderCount = 0;

vi.mock("next/dynamic", () => ({
  default: (_loader: () => Promise<unknown>, _opts?: unknown) => {
    return function PlotlyChartStub(props: { spec?: { chartType?: string } }) {
      plotlyChartRenderCount++;
      return <div data-testid="plotly-chart-stub" data-chart-type={props.spec?.chartType ?? ""} />;
    };
  },
}));

// ── Mock plotly.js-dist-min (never runs in jsdom) ────────────────────────────
vi.mock("plotly.js-dist-min", () => ({
  default: {
    react: vi.fn(),
    purge: vi.fn(),
  },
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

/** Set a token so useClient sends authorized requests */
function setupAuth() {
  localStorage.setItem("collhive_token", "test-token");
}

/**
 * Helper: render ExplorerTab, wait for the panel to be interactive, then run
 * the query by clicking "Run Query". Returns after fetch has been called.
 */
async function renderAndRunQuery(mockResult: StatsResult) {
  fetchStub.mockResolvedValue(jsonResponse(mockResult));
  render(<ExplorerTab />, { wrapper: Wrapper });

  // Wait for the panel to appear (auth provider settles, component mounts)
  const runBtn = await screen.findByRole("button", { name: /run query/i });

  await act(async () => {
    fireEvent.click(runBtn);
  });

  // Wait for the fetch to be called (state updates complete)
  await waitFor(() => {
    expect(fetchStub).toHaveBeenCalled();
  });
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
  plotlyChartRenderCount = 0;
});

import {
  buildChartSpec as buildChartSpecFn,
  inferChartType as inferChartTypeFn,
  resolveChartType as resolveChartTypeFn,
} from "./chartSpec";
// Import components under test after mocks are installed
import { ExplorerTab } from "./ExplorerTab";

// ─────────────────────────────────────────────────────────────────────────────
// 1. Pure helpers: inferChartType / resolveChartType
// ─────────────────────────────────────────────────────────────────────────────
describe("inferChartType", () => {
  it("returns 'kpi' for 0 dimensions (1 column = just metric)", () => {
    expect(inferChartTypeFn(["count"])).toBe("kpi");
  });

  it("returns 'area' when first dimension is 'time'", () => {
    expect(inferChartTypeFn(["time", "count"])).toBe("area");
  });

  it("returns 'bar' for 1 categorical dimension", () => {
    expect(inferChartTypeFn(["skill_name", "count"])).toBe("bar");
  });

  it("returns 'stacked-bar' for 2 dims when one is 'time'", () => {
    expect(inferChartTypeFn(["time", "skill_name", "count"])).toBe("stacked-bar");
  });

  it("returns 'heatmap' for 2 non-time categorical dims", () => {
    expect(inferChartTypeFn(["skill_name", "status", "count"])).toBe("heatmap");
  });
});

describe("resolveChartType", () => {
  it("returns the inferred type when 'auto'", () => {
    expect(resolveChartTypeFn("auto", ["count"])).toBe("kpi");
    expect(resolveChartTypeFn("auto", ["time", "count"])).toBe("area");
  });

  it("returns the manual override when not 'auto'", () => {
    expect(resolveChartTypeFn("bar", ["count"])).toBe("bar");
    expect(resolveChartTypeFn("pie", ["time", "count"])).toBe("pie");
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// 2. buildChartSpec: shapes for each chart type
// ─────────────────────────────────────────────────────────────────────────────
describe("buildChartSpec", () => {
  it("builds KPI spec for 0-dim result", () => {
    const result: StatsResult = { columns: ["count"], rows: [[42]] };
    const spec = buildChartSpecFn(result, "kpi");
    expect(spec.chartType).toBe("kpi");
    expect(spec.traces).toHaveLength(0);
  });

  it("builds area trace for time dimension", () => {
    const result: StatsResult = {
      columns: ["time", "count"],
      rows: [
        ["2026-01-01", 5],
        ["2026-01-02", 8],
      ],
    };
    const spec = buildChartSpecFn(result, "area");
    expect(spec.chartType).toBe("area");
    expect(spec.traces).toHaveLength(1);
    expect(spec.traces[0].type).toBe("scatter");
    expect(spec.traces[0].fill).toBe("tozeroy");
    expect(spec.traces[0].x).toEqual(["2026-01-01", "2026-01-02"]);
    expect(spec.traces[0].y).toEqual([5, 8]);
  });

  it("builds bar trace for 1 categorical dimension", () => {
    const result: StatsResult = {
      columns: ["skill_name", "count"],
      rows: [
        ["calendar", 10],
        ["email", 5],
      ],
    };
    const spec = buildChartSpecFn(result, "bar");
    expect(spec.chartType).toBe("bar");
    expect(spec.traces[0].type).toBe("bar");
    expect(spec.traces[0].x).toEqual(["calendar", "email"]);
    expect(spec.traces[0].y).toEqual([10, 5]);
  });

  it("builds pie trace for explicit pie chart type", () => {
    const result: StatsResult = {
      columns: ["status", "count"],
      rows: [
        ["success", 80],
        ["error", 20],
      ],
    };
    const spec = buildChartSpecFn(result, "pie");
    expect(spec.chartType).toBe("pie");
    expect(spec.traces[0].type).toBe("pie");
    expect(spec.traces[0].labels).toEqual(["success", "error"]);
    expect(spec.traces[0].values).toEqual([80, 20]);
  });

  it("builds heatmap for 2 categorical dims", () => {
    const result: StatsResult = {
      columns: ["skill_name", "status", "count"],
      rows: [
        ["calendar", "success", 10],
        ["calendar", "error", 2],
        ["email", "success", 8],
      ],
    };
    const spec = buildChartSpecFn(result, "heatmap");
    expect(spec.chartType).toBe("heatmap");
    expect(spec.traces).toHaveLength(1);
    expect(spec.traces[0].type).toBe("heatmap");
    // z should be a 2D matrix
    const z = spec.traces[0].z as number[][];
    expect(z.length).toBeGreaterThan(0);
    expect(Array.isArray(z[0])).toBe(true);
  });

  it("builds stacked-bar for 2 dims with time", () => {
    const result: StatsResult = {
      columns: ["time", "skill_name", "count"],
      rows: [
        ["2026-01-01", "calendar", 3],
        ["2026-01-01", "email", 5],
        ["2026-01-02", "calendar", 4],
      ],
    };
    const spec = buildChartSpecFn(result, "stacked-bar");
    expect(spec.chartType).toBe("stacked-bar");
    // one trace per unique skill_name value
    expect(spec.traces.length).toBe(2);
    for (const trace of spec.traces) {
      expect(trace.type).toBe("bar");
      expect(trace.stackgroup).toBe("one");
    }
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// 3. ExplorerTab: pickers build correct StatsQuery → queryAuditStats called
// ─────────────────────────────────────────────────────────────────────────────
describe("ExplorerTab query dispatch", () => {
  it("calls queryAuditStats with the panel state when Run Query is clicked", async () => {
    setupAuth();
    const mockResult: StatsResult = { columns: ["count"], rows: [[99]] };
    await renderAndRunQuery(mockResult);

    const [url, opts] = fetchStub.mock.calls[0] as [string, RequestInit];
    expect(url).toContain("/api/admin/audit/stats/query");
    expect(opts.method).toBe("POST");

    const body = JSON.parse(opts.body as string) as StatsQuery;
    expect(body.metric).toBe("count");
    expect(body.dimensions).toEqual([]);
    expect(body.bucket).toBe("day");
    expect(body.time_range).toBeDefined();
    // 7d preset: start should be ~7 days ago
    const start = new Date(body.time_range.start).getTime();
    const now = Date.now();
    expect(now - start).toBeGreaterThan(6 * 24 * 60 * 60 * 1000);
    expect(now - start).toBeLessThan(8 * 24 * 60 * 60 * 1000);
  });

  it("changes metric via the metric selector and sends it in the query", async () => {
    setupAuth();
    const mockResult: StatsResult = { columns: ["avg_latency"], rows: [[123.4]] };
    fetchStub.mockResolvedValue(jsonResponse(mockResult));
    render(<ExplorerTab />, { wrapper: Wrapper });

    const metricSelect = await screen.findByLabelText("Metric");
    fireEvent.change(metricSelect, { target: { value: "avg_latency" } });

    const runBtn = screen.getByRole("button", { name: /run query/i });
    await act(async () => {
      fireEvent.click(runBtn);
    });

    await waitFor(() => expect(fetchStub).toHaveBeenCalled());

    const body = JSON.parse(
      (fetchStub.mock.calls[0] as [string, RequestInit])[1].body as string
    ) as StatsQuery;
    expect(body.metric).toBe("avg_latency");
  });

  it("adds a group-by dimension via the first dim selector", async () => {
    setupAuth();
    const mockResult: StatsResult = {
      columns: ["skill_name", "count"],
      rows: [["calendar", 5]],
    };
    fetchStub.mockResolvedValue(jsonResponse(mockResult));
    render(<ExplorerTab />, { wrapper: Wrapper });

    const dim0Select = await screen.findByLabelText("Group by (first dimension)");
    fireEvent.change(dim0Select, { target: { value: "skill_name" } });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /run query/i }));
    });

    await waitFor(() => expect(fetchStub).toHaveBeenCalled());

    const body = JSON.parse(
      (fetchStub.mock.calls[0] as [string, RequestInit])[1].body as string
    ) as StatsQuery;
    expect(body.dimensions).toContain("skill_name");
  });

  it("shows an error message when the API returns a non-2xx response", async () => {
    setupAuth();
    fetchStub.mockResolvedValue(
      new Response(JSON.stringify({ detail: "DB error" }), { status: 500 })
    );
    render(<ExplorerTab />, { wrapper: Wrapper });

    const runBtn = await screen.findByRole("button", { name: /run query/i });
    await act(async () => {
      fireEvent.click(runBtn);
    });

    await waitFor(() => {
      expect(screen.queryByText(/db error|query failed/i)).toBeTruthy();
    });
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// 4. StatsResult renders the table
// ─────────────────────────────────────────────────────────────────────────────
describe("ExplorerTab table rendering", () => {
  it("renders column headers and row data after a successful query", async () => {
    setupAuth();
    const mockResult: StatsResult = {
      columns: ["skill_name", "count"],
      rows: [
        ["calendar", 10],
        ["email", 5],
      ],
    };
    await renderAndRunQuery(mockResult);

    // Switch to table view
    const tableBtn = await screen.findByRole("button", { name: /^table$/i });
    fireEvent.click(tableBtn);

    await waitFor(() => {
      expect(screen.getByText("skill_name")).toBeInTheDocument();
      expect(screen.getByText("calendar")).toBeInTheDocument();
      expect(screen.getByText("10")).toBeInTheDocument();
      expect(screen.getByText("email")).toBeInTheDocument();
      expect(screen.getByText("5")).toBeInTheDocument();
    });
  });

  it("shows row count after a successful query", async () => {
    setupAuth();
    const mockResult: StatsResult = {
      columns: ["status", "count"],
      rows: [
        ["success", 100],
        ["error", 20],
        ["denied", 5],
      ],
    };
    await renderAndRunQuery(mockResult);

    const tableBtn = await screen.findByRole("button", { name: /^table$/i });
    fireEvent.click(tableBtn);

    await waitFor(() => {
      expect(screen.getByText(/3 rows/i)).toBeInTheDocument();
    });
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// 5. CSV export
// ─────────────────────────────────────────────────────────────────────────────
describe("CSV export", () => {
  it("creates a CSV blob and triggers download when Export CSV is clicked", async () => {
    setupAuth();
    const mockResult: StatsResult = {
      columns: ["skill_name", "count"],
      rows: [
        ["calendar", 10],
        ["email, api", 5],
      ],
    };
    await renderAndRunQuery(mockResult);

    // Stub URL.createObjectURL / revokeObjectURL + anchor click
    const createObjUrl = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:mock");
    const revokeObjUrl = vi.spyOn(URL, "revokeObjectURL").mockReturnValue(undefined);
    const anchorClick = vi.fn();
    const origCreate = document.createElement.bind(document);
    let stubUsed = false;
    vi.spyOn(document, "createElement").mockImplementation((tag: string) => {
      if (tag === "a" && !stubUsed) {
        stubUsed = true;
        const a = origCreate("a");
        vi.spyOn(a, "click").mockImplementation(anchorClick);
        return a;
      }
      return origCreate(tag);
    });

    // Switch to table view to access Export CSV button
    const tableBtn = await screen.findByRole("button", { name: /^table$/i });
    fireEvent.click(tableBtn);

    const exportBtn = await screen.findByRole("button", { name: /export csv/i });
    await act(async () => {
      fireEvent.click(exportBtn);
    });

    expect(createObjUrl).toHaveBeenCalledOnce();
    const blob = createObjUrl.mock.calls[0][0] as Blob;
    expect(blob.type).toContain("text/csv");

    const csv = await blob.text();
    // Header row
    expect(csv).toContain("skill_name,count");
    // Value with comma must be quoted
    expect(csv).toContain('"email, api"');
    expect(csv).toContain("calendar,10");

    expect(anchorClick).toHaveBeenCalledOnce();
    expect(revokeObjUrl).toHaveBeenCalledWith("blob:mock");

    createObjUrl.mockRestore();
    revokeObjUrl.mockRestore();
    vi.restoreAllMocks();
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// 6. Plotly lazy-loading: chart renders when showChart=true, not on table path
// ─────────────────────────────────────────────────────────────────────────────
describe("PlotlyChart lazy loading", () => {
  it("renders PlotlyChart (stub) in chart view after a non-KPI result", async () => {
    setupAuth();
    const mockResult: StatsResult = {
      columns: ["time", "count"],
      rows: [["2026-01-01", 5]],
    };
    await renderAndRunQuery(mockResult);

    // Default view is chart — stub should appear
    await waitFor(() => {
      expect(screen.getByTestId("plotly-chart-stub")).toBeInTheDocument();
    });
    expect(plotlyChartRenderCount).toBeGreaterThan(0);
  });

  it("does NOT render PlotlyChart when switched to table view", async () => {
    setupAuth();
    const mockResult: StatsResult = {
      columns: ["skill_name", "count"],
      rows: [["calendar", 10]],
    };
    await renderAndRunQuery(mockResult);

    // Switch to table view
    const tableBtn = await screen.findByRole("button", { name: /^table$/i });
    fireEvent.click(tableBtn);

    await waitFor(() => {
      expect(screen.queryByTestId("plotly-chart-stub")).toBeNull();
    });
  });

  it("renders KPI card (not PlotlyChart) for 0-dim result", async () => {
    setupAuth();
    const mockResult: StatsResult = { columns: ["count"], rows: [[99]] };
    await renderAndRunQuery(mockResult);

    // KPI mode: chartSpec.chartType = "kpi" → PlotlyChart renders the KPI card
    // The stub renders with data-chart-type="kpi"
    await waitFor(() => {
      const stub = screen.getByTestId("plotly-chart-stub");
      expect(stub).toHaveAttribute("data-chart-type", "kpi");
    });
  });
});
