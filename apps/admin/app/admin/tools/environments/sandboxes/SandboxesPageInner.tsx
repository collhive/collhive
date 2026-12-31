"use client";

import type { EnvironmentSessionSummary } from "@collhive/types";
import { ChevronLeft } from "lucide-react";
import Link from "next/link";
import { useCallback, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { BtnLink } from "@/app/admin/_components/BtnLink";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { Pill } from "@/app/admin/_components/Pill";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { useClient } from "@/lib/client";
import {
  END_REASON_TITLE,
  NO_SANDBOXES_MESSAGE,
  ownerLabel,
  RESTART_DAEMONS_LABEL,
  restartDaemonsLabel,
  SANDBOXES_NOT_LOADED_MESSAGE,
  sandboxCaption,
  sandboxEnd,
  sandboxViewHref,
  stopLabel,
  untilLabel,
  viewLabel,
} from "@/lib/runningSandboxes";
import { ServiceContainersSection } from "../../services/_components/ServiceContainersSection";
import { RecentlyEndedSandboxes } from "../_components/RecentlyEndedSandboxes";
import { RestartSandboxDaemonsModal } from "../_components/RestartSandboxDaemonsModal";
import { StopSandboxModal } from "../_components/StopSandboxModal";
import { useSandboxPolling } from "../_components/useSandboxPolling";

const muted = { color: "var(--color-text-muted)" } as const;

/**
 * The admin "Running sandboxes" page: every live
 * execution-environment session — which environment, whose, what is using
 * it (a conversation or an automation run, never its content), and when it
 * ends on its own — refreshed every 10 s (`useSandboxPolling`: one read at
 * a time, backoff on errors, stops on a 404). **Stop** (a plain yes/no
 * confirm) ends the session and erases the sandbox; the next call to that
 * environment starts a new one. Below the table, the warm containers of
 * services with their own Stop - a section that is simply not
 * shown on a server without that route.
 */
export function SandboxesPageInner() {
  const client = useClient();
  const [endedReload, setEndedReload] = useState(0);
  const fetchSessions = useCallback(() => client.admin.listEnvironmentSessions(), [client]);
  const { sessions, loading, loaded, error, gone, refresh } = useSandboxPolling(fetchSessions);
  const [stopping, setStopping] = useState<EnvironmentSessionSummary | null>(null);
  const [restartingDaemons, setRestartingDaemons] = useState<EnvironmentSessionSummary | null>(
    null
  );

  useAgentNavigateReload(refresh);

  const now = Date.now();
  const columns: DataTableColumn<EnvironmentSessionSummary>[] = [
    {
      key: "environment",
      header: "Environment",
      render: (s) => (
        <Link
          href={sandboxViewHref(s.id)}
          className="hover:underline"
          style={{ color: "var(--color-text-primary)" }}
        >
          {s.environment.display_name}
        </Link>
      ),
    },
    {
      key: "user",
      header: "User",
      render: (s) => (
        <div className="flex flex-col py-1">
          <span>{s.user.display_name}</span>
          <span className="text-xs" style={muted}>
            {s.user.email}
          </span>
        </div>
      ),
    },
    {
      key: "used_by",
      header: "Used by",
      render: (s) => <span className="whitespace-nowrap">{ownerLabel(s.owner_kind)}</span>,
    },
    {
      key: "status",
      header: "Status",
      render: (s) => (
        <Pill variant={s.status === "running" ? "success" : "accent-outline"}>
          {s.status === "running" ? "Running" : "Starting"}
        </Pill>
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
      key: "ends",
      header: "Ends",
      render: (s) => {
        const end = sandboxEnd(s);
        return (
          <span className="whitespace-nowrap" title={END_REASON_TITLE[end.because]}>
            {untilLabel(end.at, now)}
          </span>
        );
      },
    },
    {
      key: "actions",
      header: "",
      width: "320px",
      render: (s) => (
        <div className="flex flex-wrap gap-2">
          <BtnLink
            href={sandboxViewHref(s.id)}
            data-agent-id={`btn-view-sandbox-${s.id}`}
            aria-label={viewLabel(s)}
          >
            View
          </BtnLink>
          {s.has_daemons && (
            <Btn
              size="sm"
              variant="secondary"
              data-agent-id={`btn-restart-daemons-${s.id}`}
              aria-label={restartDaemonsLabel(s)}
              onClick={() => setRestartingDaemons(s)}
            >
              {RESTART_DAEMONS_LABEL}
            </Btn>
          )}
          <Btn
            size="sm"
            variant="danger"
            data-agent-id={`btn-stop-sandbox-${s.id}`}
            aria-label={stopLabel(s)}
            onClick={() => setStopping(s)}
          >
            Stop
          </Btn>
        </div>
      ),
    },
  ];

  return (
    <div className="flex flex-1 flex-col gap-4 overflow-y-auto p-4 sm:p-8">
      <Link
        href="/admin/tools/environments"
        data-agent-id="sandboxes-back-link"
        className="inline-flex items-center gap-1 self-start text-xs transition-opacity hover:opacity-80"
        style={{ color: "var(--color-text-muted)" }}
      >
        <ChevronLeft size={12} /> Back to Environments
      </Link>
      <PageHeader
        title="Running sandboxes"
        description="Every sandbox that is running now. A sandbox ends on its own when it has been idle too long or reaches its maximum lifetime; Stop ends it at once."
      />

      {error && (
        <p className="text-sm" role="alert" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}

      <DataTable
        aria-label="Running sandboxes"
        columns={columns}
        rows={gone ? [] : sessions}
        getRowId={(s) => s.id}
        page={1}
        pageSize={Math.max(sessions.length, 1)}
        totalCount={sessions.length}
        onPageChange={() => {}}
        hideFooter
        loading={loading}
        emptyMessage={loaded && !gone ? NO_SANDBOXES_MESSAGE : SANDBOXES_NOT_LOADED_MESSAGE}
      />

      <ServiceContainersSection
        heading="Service containers"
        description="Warm containers of services. A container ends on its own when it has been idle too long or reaches its maximum lifetime; Stop ends it at once."
      />

      <RecentlyEndedSandboxes reloadKey={endedReload} />

      {restartingDaemons && (
        <RestartSandboxDaemonsModal
          sessionId={restartingDaemons.id}
          caption={sandboxCaption(restartingDaemons)}
          onClose={() => setRestartingDaemons(null)}
          onRestarted={() => {
            setRestartingDaemons(null);
            refresh();
          }}
        />
      )}
      {stopping && (
        <StopSandboxModal
          session={stopping}
          onClose={() => setStopping(null)}
          onStopped={() => {
            setStopping(null);
            refresh();
            setEndedReload((n) => n + 1);
          }}
        />
      )}
    </div>
  );
}
