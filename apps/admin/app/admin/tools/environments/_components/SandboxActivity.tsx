"use client";

import type { EnvironmentSessionCall, EnvironmentSessionDetail } from "@collhive/types";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { Pill } from "@/app/admin/_components/Pill";
import { durationLabel, timeLabel } from "@/lib/runningSandboxes";
import { SandboxSection } from "./SandboxSection";

const COLUMNS: DataTableColumn<EnvironmentSessionCall>[] = [
  {
    key: "time",
    header: "Time",
    render: (c) => <span className="whitespace-nowrap">{timeLabel(c.at)}</span>,
  },
  {
    key: "tool",
    header: "Tool",
    className: "font-mono text-xs",
    render: (c) => c.tool,
  },
  {
    key: "duration",
    header: "Duration",
    render: (c) => <span className="whitespace-nowrap">{durationLabel(c.duration_ms)}</span>,
  },
  {
    key: "result",
    header: "Result",
    render: (c) => <Pill variant={c.ok ? "success" : "error"}>{c.ok ? "OK" : "Error"}</Pill>,
  },
];

/**
 * The tool calls made in this sandbox, from the audit rows:
 * time, tool, duration and whether it worked, newest first. Never the
 * arguments or the result (they can carry employee data).
 */
export function SandboxActivity({ detail }: { detail: EnvironmentSessionDetail }) {
  return (
    <SandboxSection
      title="Activity"
      testId="sandbox-activity"
      note="The tool calls made in this sandbox. Arguments and results are not shown."
    >
      <DataTable
        aria-label="Tool calls"
        columns={COLUMNS}
        rows={detail.activity}
        getRowId={(c) => `${c.at}-${c.tool}`}
        page={1}
        pageSize={Math.max(detail.activity.length, 1)}
        totalCount={detail.activity.length}
        onPageChange={() => {}}
        hideFooter
        emptyMessage="No tool calls recorded for this sandbox."
      />
      {detail.activity_truncated && (
        <p className="mt-2 text-xs" style={{ color: "var(--color-text-muted)" }}>
          Showing the latest {detail.activity.length} calls.
        </p>
      )}
    </SandboxSection>
  );
}
