"use client";

import { useCallback, useEffect, useState } from "react";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { usePolledRead } from "@/app/admin/tools/environments/_components/usePolledRead";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { useClient } from "@/lib/client";
import { ACTIVITY_NOT_LOADED_MESSAGE } from "@/lib/platformActivity";
import { SANDBOX_POLL_INTERVAL_MS } from "@/lib/runningSandboxes";
import { ActivityTotals } from "./_components/ActivityTotals";
import { AttributionNotice } from "./_components/AttributionNotice";
import { ConnectionsSection } from "./_components/ConnectionsSection";
import { OtherHolders } from "./_components/OtherHolders";
import { ProcessCard } from "./_components/ProcessCard";
import { TurnsTable } from "./_components/TurnsTable";
import { UpdatedAgo } from "./_components/UpdatedAgo";

const muted = { color: "var(--color-text-muted)" } as const;

/**
 * The admin Activity page: who holds the database's
 * connections and which turns and calls run right now - live only, view only,
 * no content. Refreshed on the sandboxes view's interval through the same
 * `usePolledRead` (one read at a time, backoff on errors), paused while the
 * tab is hidden.
 */
export function ActivityPageInner() {
  const client = useClient();
  const fetchActivity = useCallback(() => client.admin.getPlatformActivity(), [client]);
  const { data, loaded, error, refresh } = usePolledRead(fetchActivity, {
    intervalMs: SANDBOX_POLL_INTERVAL_MS,
    isUnavailable: () => false,
    unavailableMessage: ACTIVITY_NOT_LOADED_MESSAGE,
    errorFallback: ACTIVITY_NOT_LOADED_MESSAGE,
    pauseWhenHidden: true,
  });
  useAgentNavigateReload(refresh);

  const [receivedAt, setReceivedAt] = useState<number | null>(null);
  useEffect(() => {
    if (data) setReceivedAt(Date.now());
  }, [data]);

  return (
    <div className="flex flex-1 flex-col gap-4 overflow-y-auto p-4 sm:p-8">
      <PageHeader
        title="Activity"
        description="What the platform is doing right now: database connections, chat turns and the model and tool calls in flight."
      />

      {error && (
        <p className="text-sm" role="alert" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}

      {!data && !error && !loaded && (
        <p className="text-sm" style={muted}>
          Loading…
        </p>
      )}

      {data && (
        <>
          <ActivityTotals totals={data.totals} />
          <UpdatedAgo receivedAt={receivedAt} />
          <AttributionNotice attribution={data.attribution} />
          <TurnsTable turns={data.turns} truncated={data.turns_truncated} />
          <section className="flex flex-col gap-2" data-testid="activity-processes">
            <h2 className="text-sm font-semibold" style={{ color: "var(--color-text-primary)" }}>
              Processes
            </h2>
            {data.processes.length === 0 ? (
              <p className="text-xs" style={muted}>
                No process is reporting.
              </p>
            ) : (
              data.processes.map((p) => <ProcessCard key={p.id} process={p} />)
            )}
          </section>
          <ConnectionsSection
            connections={data.connections}
            database={data.database}
            processes={data.processes}
            turns={data.turns}
          />
          <OtherHolders holders={data.other_holders} />
        </>
      )}
    </div>
  );
}
