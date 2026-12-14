"use client";

import type { EnvironmentSessionFileIn } from "@collhive/types";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { formatBytes, timeLabel } from "@/lib/runningSandboxes";

const COLUMNS: DataTableColumn<EnvironmentSessionFileIn>[] = [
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
  {
    key: "via",
    header: "Brought in by",
    render: (f) =>
      f.via === "import_attachment" ? (
        <span className="font-mono text-xs">import_attachment</span>
      ) : (
        "Attached to a message"
      ),
  },
];

/** Files copied into the sandbox: names and sizes only, never contents. */
export function SandboxFilesIn({
  files,
  truncated,
}: {
  files: EnvironmentSessionFileIn[];
  truncated?: boolean;
}) {
  return (
    <div data-testid="sandbox-files-in">
      <DataTable
        aria-label="Files in"
        columns={COLUMNS}
        rows={files}
        getRowId={(f) => `${f.at}-${f.name}`}
        page={1}
        pageSize={Math.max(files.length, 1)}
        totalCount={files.length}
        onPageChange={() => {}}
        hideFooter
        emptyMessage="No files were copied into this sandbox."
      />
      {truncated && (
        <p className="mt-2 text-xs" style={{ color: "var(--color-text-muted)" }}>
          Showing the latest {files.length} files.
        </p>
      )}
    </div>
  );
}
