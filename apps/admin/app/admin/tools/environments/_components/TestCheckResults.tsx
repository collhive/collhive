"use client";

import type { EnvironmentTestCheck } from "@collhive/types";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { checkKindLabel } from "@/lib/environmentJobs";

interface CheckRow extends EnvironmentTestCheck {
  key: string;
}

const COLUMNS: DataTableColumn<CheckRow>[] = [
  {
    key: "check",
    header: "Check",
    render: (row) => <span className="whitespace-nowrap">{checkKindLabel(row.check)}</span>,
  },
  {
    key: "name",
    header: "Name",
    className: "font-mono text-xs text-[var(--color-text-secondary)]",
    render: (row) => row.name,
  },
  {
    key: "result",
    header: "Result",
    render: (row) => (
      <span
        className="whitespace-nowrap text-xs font-semibold"
        style={{ color: row.ok ? "var(--color-success)" : "var(--color-error-on-elevated)" }}
      >
        <span aria-hidden="true">{row.ok ? "✓ " : "✗ "}</span>
        {row.ok ? "Passed" : "Failed"}
      </span>
    ),
  },
  {
    key: "detail",
    header: "Detail",
    className: "text-xs text-[var(--color-text-secondary)]",
    render: (row) => <span className="whitespace-pre-wrap break-words">{row.detail || "—"}</span>,
  },
];

/**
 * The latest test's per-check results: the build, the
 * sandbox, one row per declared tool, exec and the file round trip, each
 * passed or failed in text with a ✓ / ✗ beside it, and the server's detail.
 */
export function TestCheckResults({ results }: { results: EnvironmentTestCheck[] }) {
  const rows = results.map((r, i) => ({ ...r, key: `${i}-${r.check}-${r.name}` }));
  return (
    <DataTable
      aria-label="Test checks"
      columns={COLUMNS}
      rows={rows}
      getRowId={(row) => row.key}
      page={1}
      pageSize={Math.max(rows.length, 1)}
      totalCount={rows.length}
      onPageChange={() => {}}
      hideFooter
      emptyMessage="This test recorded no checks."
    />
  );
}
