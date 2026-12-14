"use client";

import type { EnvironmentSessionLive, SandboxProcessRow } from "@collhive/types";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { formatBytes, runningFor } from "@/lib/runningSandboxes";
import { SandboxLiveNote } from "./SandboxLiveNote";
import { SandboxSection } from "./SandboxSection";

const COLUMNS: DataTableColumn<SandboxProcessRow>[] = [
  { key: "name", header: "Program", className: "font-mono text-xs", render: (p) => p.name },
  { key: "pid", header: "PID", className: "font-mono text-xs", render: (p) => p.pid },
  {
    key: "running",
    header: "Running for",
    render: (p) => <span className="whitespace-nowrap">{runningFor(p.running_seconds)}</span>,
  },
  {
    key: "cpu",
    header: "CPU",
    render: (p) => <span className="whitespace-nowrap">{p.cpu_percent.toFixed(1)}%</span>,
  },
  {
    key: "memory",
    header: "Memory",
    render: (p) => <span className="whitespace-nowrap">{formatBytes(p.memory_bytes)}</span>,
  },
];

/**
 * What is running inside now — running sandboxes only. The
 * program name only, never a command line or a path. CPU is the process's
 * average since it started.
 */
export function SandboxProcesses({ live }: { live: EnvironmentSessionLive }) {
  const processes = live.processes;
  return (
    <SandboxSection
      title="Processes"
      testId="sandbox-processes"
      note="Program names only; command lines are never shown. CPU is the average since the process started."
    >
      <SandboxLiveNote live={live} />
      {processes && (
        <>
          <DataTable
            aria-label="Processes"
            columns={COLUMNS}
            rows={processes}
            getRowId={(p) => String(p.pid)}
            page={1}
            pageSize={Math.max(processes.length, 1)}
            totalCount={processes.length}
            onPageChange={() => {}}
            hideFooter
            emptyMessage="Nothing is running in this sandbox."
          />
          {live.processes_truncated && (
            <p className="mt-2 text-xs" style={{ color: "var(--color-text-muted)" }}>
              Showing the first {processes.length} processes.
            </p>
          )}
        </>
      )}
    </SandboxSection>
  );
}
