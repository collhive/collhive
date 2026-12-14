/**
 * The Stats Explorer shows the estimated-cost metric as dollars
 * with the shared chat-core formatter ("≈ $0.012"), and the cost chart plots
 * the decimal strings the API sends as numbers.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { buildChartSpec } from "./chartSpec";
import { StatsTable } from "./StatsTable";

describe("StatsTable - the cost metric", () => {
  it("formats sum_cost_usd as an approximate dollar amount", () => {
    render(
      <StatsTable
        result={{
          columns: ["user", "sum_cost_usd"],
          rows: [
            ["Alice", "0.01234500"],
            ["Bob", "12.3456"],
            ["Idle", null],
          ],
        }}
      />
    );
    expect(screen.getByText("≈ $0.012")).toBeInTheDocument();
    expect(screen.getByText("≈ $12.35")).toBeInTheDocument();
  });

  it("leaves other metrics as they are", () => {
    render(<StatsTable result={{ columns: ["user", "count"], rows: [["Alice", 7]] }} />);
    expect(screen.getByText("7")).toBeInTheDocument();
  });
});

describe("chartSpec - decimal strings", () => {
  it("plots a one-dimension cost bar chart with numeric values", () => {
    const spec = buildChartSpec(
      {
        columns: ["user", "sum_cost_usd"],
        rows: [
          ["Alice", "0.0123"],
          ["Bob", "1.5"],
        ],
      },
      "bar"
    );
    expect(spec?.traces[0].y).toEqual([0.0123, 1.5]);
  });
});
