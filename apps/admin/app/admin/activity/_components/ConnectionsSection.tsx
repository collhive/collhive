"use client";

import type { ConnectionOut, DatabaseActivity, ProcessOut, TurnOut } from "@collhive/types";
import { useState } from "react";
import { CollapsibleSection } from "@/app/admin/_components/CollapsibleSection";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { byStateLabel, holderLabel, secondsLabel } from "@/lib/platformActivity";

/** Every database connection. Long, so collapsed by default; the state counts stay in the header. */
export function ConnectionsSection({
  connections,
  database,
  processes,
  turns,
}: {
  connections: ConnectionOut[];
  database: DatabaseActivity;
  processes: ProcessOut[];
  turns: TurnOut[];
}) {
  const [expanded, setExpanded] = useState(false);
  const processLabel = (id: string | null) =>
    id ? (processes.find((p) => p.id === id)?.label ?? "—") : "—";

  const columns: DataTableColumn<ConnectionOut>[] = [
    { key: "pid", header: "PID", className: "font-mono text-xs", render: (c) => c.pid },
    {
      key: "process",
      header: "Process",
      className: "font-mono text-xs",
      render: (c) => processLabel(c.process_id),
    },
    { key: "listen", header: "LISTEN", render: (c) => (c.listen ? "LISTEN" : "") },
    { key: "state", header: "State", render: (c) => c.state ?? "—" },
    {
      key: "seconds",
      header: "In state",
      className: "font-mono text-xs",
      render: (c) => secondsLabel(c.state_seconds),
    },
    {
      key: "wait",
      header: "Wait event",
      className: "font-mono text-xs",
      render: (c) =>
        c.wait_event
          ? `${c.wait_event_type ?? ""}${c.wait_event_type ? ":" : ""}${c.wait_event}`
          : "—",
    },
    { key: "holder", header: "Holder", render: (c) => holderLabel(c.holder, turns) },
  ];

  return (
    <section
      data-testid="activity-connections"
      style={{ border: "1px solid var(--color-border-dark)" }}
    >
      <CollapsibleSection
        label="Connections"
        count={connections.length}
        isExpanded={expanded}
        onToggle={() => setExpanded((v) => !v)}
        headerRight={
          <span
            className="text-xs"
            data-testid="connections-by-state"
            style={{ color: "var(--color-text-muted)" }}
          >
            {byStateLabel(database.by_state)}
          </span>
        }
      >
        <DataTable
          aria-label="Database connections"
          columns={columns}
          rows={connections}
          getRowId={(c) => String(c.pid)}
          page={1}
          pageSize={Math.max(connections.length, 1)}
          totalCount={connections.length}
          onPageChange={() => {}}
          hideFooter
          emptyMessage="No connections."
        />
      </CollapsibleSection>
    </section>
  );
}
