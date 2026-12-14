"use client";

import { formatCostUsd } from "@collhive/chat-core";
import type { StatsResult } from "@collhive/types";
import { Download } from "lucide-react";

interface StatsTableProps {
  result: StatsResult;
}

function csvEscape(v: unknown): string {
  const s = String(v ?? "");
  return s.includes(",") || s.includes('"') || s.includes("\n") ? `"${s.replace(/"/g, '""')}"` : s;
}

function exportCsv(result: StatsResult): void {
  const header = result.columns.map(csvEscape).join(",");
  const body = result.rows.map((row) => row.map(csvEscape).join(",")).join("\n");
  const csv = [header, body].join("\n");

  const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "audit-stats.csv";
  a.click();
  URL.revokeObjectURL(url);
}

export function StatsTable({ result }: StatsTableProps) {
  if (result.columns.length === 0) {
    return (
      <p className="py-8 text-center text-sm" style={{ color: "var(--color-text-muted)" }}>
        No data returned.
      </p>
    );
  }

  return (
    <div>
      <div className="mb-3 flex items-center justify-between">
        <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {result.rows.length} row{result.rows.length !== 1 ? "s" : ""}
        </span>
        <button
          type="button"
          onClick={() => exportCsv(result)}
          className="flex items-center gap-1.5 rounded-none px-3 py-1.5 text-xs font-medium transition-colors"
          style={{
            background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
            border: "1px solid var(--color-border-dark)",
            color: "var(--color-text-secondary)",
          }}
          aria-label="Export CSV"
        >
          <Download size={12} />
          Export CSV
        </button>
      </div>

      <div
        className="overflow-x-auto rounded-none border"
        style={{ borderColor: "var(--color-border-dark)" }}
      >
        <table className="w-full">
          <thead>
            <tr style={{ borderBottom: "1px solid var(--color-border-dark)" }}>
              {result.columns.map((col) => (
                <th
                  key={col}
                  className="pb-3 pt-3 text-left text-xs font-semibold uppercase tracking-wider"
                  style={{ color: "var(--color-text-secondary)", padding: "12px 16px" }}
                >
                  {col}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {result.rows.map((row, ri) => {
              // Rows have no stable id — use first-cell value + row index as composite key
              const rowKey = `row-${ri}-${String(row[0] ?? ri)}`;
              return (
                <tr
                  key={rowKey}
                  style={{ borderBottom: "1px solid var(--color-border-dark)" }}
                  className="transition-colors"
                >
                  {result.columns.map((col) => {
                    const ci = result.columns.indexOf(col);
                    return (
                      <td
                        key={col}
                        className="px-4 py-3 font-mono text-xs"
                        style={{ color: "var(--color-text-secondary)" }}
                      >
                        {col === "sum_cost_usd" && row[ci] != null
                          ? `≈ ${formatCostUsd(String(row[ci]))}`
                          : String(row[ci] ?? "")}
                      </td>
                    );
                  })}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}
