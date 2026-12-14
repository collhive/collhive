"use client";

import type { ServiceContainerSummary } from "@collhive/types";
import Link from "next/link";
import { useCallback, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { Pill } from "@/app/admin/_components/Pill";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { usePolledRead } from "@/app/admin/tools/environments/_components/usePolledRead";
import { useClient } from "@/lib/client";
import { sandboxEnd, untilLabel } from "@/lib/runningSandboxes";
import { versionLabel } from "@/lib/services";
import { StopServiceContainerModal } from "./StopServiceContainerModal";

function isUnavailable(e: unknown): boolean {
  return (e as { status?: unknown } | null)?.status === 404;
}

const END_TITLE = {
  idle: "Ends when it has been idle for the service's idle timeout",
  lifetime: "Ends at the service's maximum lifetime",
} as const;

/** "Stop the container of Customer lookup, version 3". */
export function stopContainerLabel(
  c: Pick<ServiceContainerSummary, "service" | "revision_number">
): string {
  const version = c.revision_number != null ? `, version ${c.revision_number}` : "";
  return `Stop the container of ${c.service.display_name}${version}`;
}

/**
 * The live warm containers of services, refreshed every 10 s
 * (`usePolledRead`: one read at a time, backoff on errors). `serviceId`
 * limits it to one service (the Status tab); without it every service's
 * containers are listed with a link to each service (the Running sandboxes
 * page). A server without the route (404) shows nothing at all. **Stop** is a
 * plain yes/no confirm.
 */
export function ServiceContainersSection({
  serviceId,
  heading,
  description,
  headingLevel = 2,
}: {
  serviceId?: string;
  heading: string;
  description?: string;
  headingLevel?: 2 | 3;
}) {
  const client = useClient();
  const fetchContainers = useCallback(
    () => client.admin.listServiceContainers(serviceId),
    [client, serviceId]
  );
  const { data, loading, loaded, error, gone, refresh } = usePolledRead(fetchContainers, {
    isUnavailable,
    unavailableMessage: "",
    errorFallback: "Failed to load the service containers",
  });
  const [stopping, setStopping] = useState<ServiceContainerSummary | null>(null);

  if (gone) return null;
  const rows = data ?? [];
  const now = Date.now();

  const columns: DataTableColumn<ServiceContainerSummary>[] = [
    ...(serviceId
      ? []
      : [
          {
            key: "service",
            header: "Service",
            render: (c: ServiceContainerSummary) => (
              <Link
                href={`/admin/tools/services/${c.service.id}`}
                className="hover:underline"
                style={{ color: "var(--color-text-primary)" }}
              >
                {c.service.display_name}
              </Link>
            ),
          },
        ]),
    {
      key: "version",
      header: "Version",
      render: (c) => (
        <span className="flex flex-wrap items-center gap-1 whitespace-nowrap">
          <span className="font-mono text-xs">
            {c.revision_number != null ? versionLabel(c.revision_number) : "-"}
          </span>
          {c.published_revision && <Pill variant="accent-outline">Published</Pill>}
        </span>
      ),
    },
    {
      key: "status",
      header: "Status",
      render: (c) => (
        <Pill variant={c.status === "running" ? "success" : "accent-outline"}>
          {c.status === "running" ? "Running" : "Starting"}
        </Pill>
      ),
    },
    {
      key: "started",
      header: "Started",
      render: (c) => <span className="whitespace-nowrap">{relativeTime(c.started_at)}</span>,
    },
    {
      key: "last_used",
      header: "Last used",
      render: (c) => <span className="whitespace-nowrap">{relativeTime(c.last_used_at)}</span>,
    },
    {
      key: "ends",
      header: "Ends",
      render: (c) => {
        const end = sandboxEnd(c);
        return (
          <span className="whitespace-nowrap" title={END_TITLE[end.because]}>
            {untilLabel(end.at, now)}
          </span>
        );
      },
    },
    {
      key: "actions",
      header: "",
      width: "100px",
      render: (c) => (
        <Btn
          size="sm"
          variant="danger"
          data-agent-id={`btn-stop-container-${c.id}`}
          aria-label={stopContainerLabel(c)}
          onClick={() => setStopping(c)}
        >
          Stop
        </Btn>
      ),
    },
  ];

  const Heading = headingLevel === 2 ? "h2" : "h3";
  return (
    <section aria-label={heading} className="flex flex-col gap-3" data-testid="service-containers">
      <div>
        <Heading
          className={headingLevel === 2 ? "text-lg font-semibold" : "text-sm font-semibold"}
          style={{ color: "var(--color-text-primary)" }}
        >
          {heading}
        </Heading>
        {description && (
          <p className="mt-1 text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
            {description}
          </p>
        )}
      </div>
      {error && (
        <p className="text-sm" role="alert" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
      <DataTable
        aria-label={heading}
        columns={columns}
        rows={rows}
        getRowId={(c) => c.id}
        page={1}
        pageSize={Math.max(rows.length, 1)}
        totalCount={rows.length}
        onPageChange={() => {}}
        hideFooter
        loading={loading}
        emptyMessage={loaded ? "No containers are running." : "The containers could not be loaded."}
      />
      {stopping && (
        <StopServiceContainerModal
          container={stopping}
          onClose={() => setStopping(null)}
          onStopped={() => {
            setStopping(null);
            refresh();
          }}
        />
      )}
    </section>
  );
}
