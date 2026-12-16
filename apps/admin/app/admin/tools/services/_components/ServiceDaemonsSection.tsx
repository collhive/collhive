"use client";

import { useCallback, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { usePolledRead } from "@/app/admin/tools/environments/_components/usePolledRead";
import { useClient } from "@/lib/client";
import { RestartServiceDaemonsModal } from "./RestartServiceDaemonsModal";
import { ServiceDaemonDetails } from "./ServiceDaemonDetails";
import { ServiceDaemonRow } from "./ServiceDaemonRow";

function isUnavailable(e: unknown): boolean {
  return (e as { status?: unknown } | null)?.status === 404;
}

export const DAEMONS_SHARED_NOTE =
  "Daemons are shared by every employee of the service: each runs once in the container, whoever calls.";

/**
 * A service's daemons on the Status tab: the PUBLISHED version's, each with its state, restart
 * count, a notice when CollHive gave up on it and a collapsible log, re-read every 10 s while the
 * tab is open (`usePolledRead`: one read at a time, paused while the browser tab is hidden), and
 * **Restart daemons** (a plain yes/no confirm). The draft's daemons, when they differ, are listed
 * below as part of the draft: they run once it is published. Shows nothing when neither the
 * published version nor the draft has daemons.
 */
export function ServiceDaemonsSection({
  serviceId,
  serviceName,
}: {
  serviceId: string;
  serviceName: string;
}) {
  const client = useClient();
  const fetchDaemons = useCallback(
    () => client.admin.getServiceDaemons(serviceId),
    [client, serviceId]
  );
  const { data, loading, error, gone, refresh } = usePolledRead(fetchDaemons, {
    isUnavailable,
    unavailableMessage: "",
    errorFallback: "Failed to load the daemons",
    pauseWhenHidden: true,
  });
  const [restarting, setRestarting] = useState(false);

  if (gone) return null;
  const daemons = data?.daemons ?? [];
  const draft = data?.draft_daemons ?? [];
  if (data && daemons.length === 0 && draft.length === 0) return null;
  if (!data && !error) return null;

  return (
    <section aria-label="Daemons" className="flex flex-col gap-3" data-testid="service-daemons">
      <div>
        <h3 className="text-sm font-semibold" style={{ color: "var(--color-text-primary)" }}>
          Daemons
        </h3>
        <p className="mt-1 text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
          Long-running processes the service's container keeps up beside its calls, such as a search
          engine the code talks to on localhost. {DAEMONS_SHARED_NOTE}
        </p>
      </div>
      {error && (
        <p className="text-sm" role="alert" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
      {data?.live_error && (
        <p
          role="status"
          data-testid="service-daemons-live-error"
          className="text-xs"
          style={{ color: "var(--color-attention)" }}
        >
          {data.live_error}
        </p>
      )}
      {daemons.length > 0 && (
        <>
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {data?.container_running
              ? `Version ${data.revision_number}, running now.`
              : `Version ${data?.revision_number}: no container is running; the next call starts one.`}
          </p>
          <ul aria-busy={loading} className="flex flex-col gap-2">
            {daemons.map((d) => (
              <ServiceDaemonRow
                key={d.definition.name}
                daemon={d}
                onRefresh={refresh}
                refreshing={loading}
              />
            ))}
          </ul>
          <div>
            <Btn
              size="sm"
              variant="secondary"
              data-agent-id="btn-restart-daemons"
              onClick={() => setRestarting(true)}
            >
              Restart daemons
            </Btn>
          </div>
        </>
      )}
      {draft.length > 0 && (
        <div data-testid="service-daemons-draft" className="flex flex-col gap-2">
          <h4 className="text-xs font-semibold" style={{ color: "var(--color-text-secondary)" }}>
            Draft daemons
          </h4>
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {daemons.length > 0
              ? "The draft declares different daemons. They run once the draft is published."
              : "Nothing is published yet. These daemons run once a version is published."}
          </p>
          <ul className="flex flex-col gap-2">
            {draft.map((d) => (
              <li
                key={d.name}
                className="flex flex-col gap-1 border p-3"
                style={{ borderColor: "var(--color-border)" }}
              >
                <span
                  className="font-mono text-sm font-semibold"
                  style={{ color: "var(--color-text-primary)" }}
                >
                  {d.name}
                </span>
                <ServiceDaemonDetails daemon={d} />
              </li>
            ))}
          </ul>
        </div>
      )}
      {restarting && (
        <RestartServiceDaemonsModal
          serviceId={serviceId}
          serviceName={serviceName}
          onClose={() => setRestarting(false)}
          onRestarted={() => {
            setRestarting(false);
            refresh();
          }}
        />
      )}
    </section>
  );
}
