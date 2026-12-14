"use client";

import type { ServiceRevisionResponse, ServiceRevisionSummary } from "@collhive/types";
import { useEffect, useState } from "react";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { ServiceVersionDiff } from "./ServiceVersionDiff";

/**
 * The extra row under a version: the error of a failed version and, once the
 * admin asked for it, the diff of the version (read from the version itself).
 */
export function ServiceVersionDetails({
  serviceId,
  revision,
  showDiff,
}: {
  serviceId: string;
  revision: ServiceRevisionSummary;
  showDiff: boolean;
}) {
  const client = useClient();
  const [full, setFull] = useState<ServiceRevisionResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!showDiff) return;
    let cancelled = false;
    client.admin
      .getServiceRevision(serviceId, revision.id)
      .then((r) => {
        if (!cancelled) setFull(r);
      })
      .catch((e) => {
        if (!cancelled) setError(apiErrorText(e, "Failed to load the changes"));
      });
    return () => {
      cancelled = true;
    };
  }, [client, serviceId, revision.id, showDiff]);

  return (
    <div className="flex flex-col gap-3 px-4 py-3">
      {revision.status === "failed" && (
        <p
          data-testid={`version-error-${revision.number}`}
          className="whitespace-pre-wrap break-words font-mono text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {revision.error ?? "The tools could not be extracted."}
        </p>
      )}
      {showDiff && error && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
      {showDiff && !error && !full && (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Loading the changes…
        </p>
      )}
      {showDiff && full && <ServiceVersionDiff revision={full} />}
    </div>
  );
}
