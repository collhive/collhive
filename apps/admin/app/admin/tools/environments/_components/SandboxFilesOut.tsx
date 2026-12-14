"use client";

import type { EnvironmentSessionFileOut } from "@collhive/types";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { formatBytes, timeLabel } from "@/lib/runningSandboxes";

const COLUMNS: DataTableColumn<EnvironmentSessionFileOut>[] = [
  { key: "name", header: "File", className: "font-mono text-xs", render: (f) => f.name },
  {
    key: "size",
    header: "Size",
    render: (f) => <span className="whitespace-nowrap">{formatBytes(f.size)}</span>,
  },
  {
    key: "time",
    header: "Time",
    render: (f) => <span className="whitespace-nowrap">{timeLabel(f.at)}</span>,
  },
];

/** Files delivered from the sandbox's /work/out with an answer: names and sizes only. */
export function SandboxFilesOut({
  files,
  truncated,
}: {
  files: EnvironmentSessionFileOut[];
  truncated?: boolean;
}) {
  return (
    <div data-testid="sandbox-files-out">
      <DataTable
        aria-label="Files out"
        columns={COLUMNS}
        rows={files}
        getRowId={(f) => `${f.at}-${f.name}`}
        page={1}
        pageSize={Math.max(files.length, 1)}
        totalCount={files.length}
        onPageChange={() => {}}
        hideFooter
        emptyMessage="No files were delivered from this sandbox."
      />
      {truncated && (
        <p className="mt-2 text-xs" style={{ color: "var(--color-text-muted)" }}>
          Showing the latest {files.length} files.
        </p>
      )}
    </div>
  );
}
