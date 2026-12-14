"use client";

import type { ServiceResponse, ServiceSessionSummary } from "@collhive/types";
import { useCallback, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { Pill } from "@/app/admin/_components/Pill";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { usePolledRead } from "@/app/admin/tools/environments/_components/usePolledRead";
import { useClient } from "@/lib/client";
import { versionLabel } from "@/lib/services";
import { EndServiceSessionModal, sessionEmployee } from "./EndServiceSessionModal";

function isUnavailable(e: unknown): boolean {
  return (e as { status?: unknown } | null)?.status === 404;
}

/**
 * The kept-open processes of a service that keeps one per employee, on
 * its Status tab, re-read every 10 s: the employee, the version, when each started and was
 * last used, whether a call is running in it. Never a credential. **End** is a plain yes/no
 * confirm. Nothing is shown for a service that starts a fresh process per call, unless
 * processes are still listed (the setting was just switched).
 */
export function ServiceSessionsSection({ service }: { service: ServiceResponse }) {
  const client = useClient();
  const fetchSessions = useCallback(
    () => client.admin.listServiceSessions(service.id),
    [client, service.id]
  );
  const { data, loading, loaded, error, gone, refresh } = usePolledRead(fetchSessions, {
    isUnavailable,
    unavailableMessage: "",
    errorFallback: "Failed to load the kept processes",
  });
  const [ending, setEnding] = useState<ServiceSessionSummary | null>(null);
  const rows = data ?? [];
  // A per-call service has none; they are shown only while some are still listed.
  if (gone || (service.lifecycle !== "per_user" && rows.length === 0)) return null;

  const columns: DataTableColumn<ServiceSessionSummary>[] = [
    {
      key: "employee",
      header: "Employee",
      render: (s) => <span>{s.user ? s.user.display_name : "-"}</span>,
    },
    {
      key: "email",
      header: "Email",
      render: (s) => <span className="text-xs">{s.user?.email ?? ""}</span>,
    },
    {
      key: "version",
      header: "Version",
      render: (s) => (
        <span className="font-mono text-xs">
          {s.revision_number != null ? versionLabel(s.revision_number) : "-"}
        </span>
      ),
    },
    {
      key: "started",
      header: "Started",
      render: (s) => <span className="whitespace-nowrap">{relativeTime(s.started_at)}</span>,
    },
    {
      key: "last_used",
      header: "Last used",
      render: (s) => <span className="whitespace-nowrap">{relativeTime(s.last_used_at)}</span>,
    },
    {
      key: "calls",
      header: "Calls",
      render: (s) => (
        <span className="flex items-center gap-1 whitespace-nowrap">
          <span className="font-mono text-xs">{s.requests}</span>
          {s.busy && <Pill variant="accent-outline">Running now</Pill>}
        </span>
      ),
    },
    {
      key: "actions",
      header: "",
      width: "100px",
      render: (s) => (
        <Btn
          size="sm"
          variant="danger"
          data-agent-id={`btn-end-session-${s.id}`}
          aria-label={`End the process of ${sessionEmployee(s)}`}
          onClick={() => setEnding(s)}
        >
          End
        </Btn>
      ),
    },
  ];

  return (
    <section
      aria-label="Kept processes"
      className="flex flex-col gap-3"
      data-testid="service-sessions"
    >
      <div>
        <h3 className="text-sm font-semibold" style={{ color: "var(--color-text-primary)" }}>
          Kept processes
        </h3>
        <p className="mt-1 text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
          One process per employee, reused by their next calls. A process ends on its own when its
          employee has not used it for the idle time, at its lifetime, or when a setting, a secret
          or their credential changes; End ends it at once.
        </p>
      </div>
      {error && (
        <p className="text-sm" role="alert" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
      <DataTable
        aria-label="Kept processes"
        columns={columns}
        rows={rows}
        getRowId={(s) => s.id}
        page={1}
        pageSize={Math.max(rows.length, 1)}
        totalCount={rows.length}
        onPageChange={() => {}}
        hideFooter
        loading={loading}
        emptyMessage={loaded ? "No process is kept open." : "The processes could not be loaded."}
      />
      {ending && (
        <EndServiceSessionModal
          serviceId={service.id}
          session={ending}
          onClose={() => setEnding(null)}
          onEnded={() => {
            setEnding(null);
            refresh();
          }}
        />
      )}
    </section>
  );
}
